"""UI smoke tests (pytest-qt, offscreen). Skipped when PySide6 / pytest-qt are missing."""
import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from PySide6.QtCore import Qt  # noqa: E402

from pspurp.core import Layout, Library, Settings, SyncState, card_from_path, plan_two_way  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.add_game import AddGameDialog  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.export_dialog import ExportDialog  # noqa: E402
from pspurp.ui.game_detail import GameDetailDialog  # noqa: E402
from pspurp.ui.main_window import MainWindow  # noqa: E402
from pspurp.ui.sync_dialog import SyncDialog  # noqa: E402

from conftest import make_game  # noqa: E402


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    from test_itch import FakeHttp
    c = AppContext(s, Library(tmp_path / "lib"))
    c.itch_http = FakeHttp()   # no network from the UI tests; every itch call answers 404
    return c


def test_main_window_empty_state(ctx, qtbot):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    assert win.library.stack.currentWidget() is win.library.empty
    for i in range(4):
        win.show_page(i)
        assert win.stack.currentIndex() == i


def test_add_game_dialog_imports_on_worker(ctx, qtbot, tmp_path):
    src = make_game(tmp_path / "src", "Smoke Quest")
    dlg = AddGameDialog(ctx, None)
    qtbot.addWidget(dlg)
    with qtbot.waitSignal(ctx.library_changed, timeout=60000):
        dlg.start([src])
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=60000)
    assert [g.title for g in ctx.library.games()] == ["Smoke Quest"]
    assert dlg.added and not dlg.failures


def test_add_game_refuses_non_game(ctx, qtbot, tmp_path):
    bad = tmp_path / "not-a-game"
    bad.mkdir()
    (bad / "readme.txt").write_text("hi")
    dlg = AddGameDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg.start([bad])
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=30000)
    assert dlg.failures and not dlg.added
    assert ctx.library.games() == []
    assert dlg.res_title.text() == "The game couldn't be added"


def test_add_game_several_failures_say_games(ctx, qtbot, tmp_path):
    zero = tmp_path / "zero.zip"
    zero.write_bytes(b"")
    kanji = tmp_path / "日本語のゲーム"
    kanji.mkdir()
    (kanji / "readme.txt").write_text("hi")
    dlg = AddGameDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg.start([zero, kanji])
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=30000)
    assert [n for n, _ in dlg.failures] == ["zero.zip", "日本語のゲーム"] and not dlg.added
    assert dlg.res_title.text() == "The 2 games couldn't be added"


def test_add_game_asks_before_a_game_that_will_lack_something(ctx, qtbot, tmp_path, monkeypatch):
    from test_gamemaker import pc_game

    from pspurp.ui import import_ask
    asked, answers = [], [False, True, False]

    def confirm(parent, title, message, yes="", no="", **_kw):
        asked.append((parent, title, message))
        return answers.pop(0)
    monkeypatch.setattr(import_ask, "confirm", confirm)
    shaders = [pc_game(tmp_path / f"s{n}", code=b"\1\0\0\0\0shader_set\0" + bytes([n])) for n in range(3)]
    dlg = AddGameDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg.start(shaders[:2])      # no to the first one, the second still gets its turn
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=30000)
    assert len(dlg.added) == len(ctx.library.games()) == 1 and not dlg.failures and len(asked) == 2
    assert asked[0][0] is dlg and "anyway?" in asked[0][1] and "• It uses shaders" in asked[0][2]
    dlg._reset()
    dlg.start([shaders[2]])     # no: back to the start, no error
    qtbot.waitUntil(lambda: dlg.job is None and dlg.stack.currentIndex() == 0, timeout=30000)
    assert len(ctx.library.games()) == 1 and not dlg.failures and len(asked) == 3


def test_a_question_nobody_can_answer_ends_with_the_job(ctx, qtbot):
    from pspurp.core import CancelToken
    from pspurp.ui.import_ask import ImportAsker
    from pspurp.ui.jobs import Job
    asker = ImportAsker(ctx)
    asker._asked.disconnect()
    job = Job(lambda progress, cancel: asker.ask("X", ["y"], cancel))
    assert isinstance(job.token, CancelToken)
    with qtbot.waitSignal(job.cancelled, timeout=5000):
        job.start()
        job.cancel()


def test_gamemaker_page_offers_controls_and_warns_about_memory(ctx, qtbot, tmp_path):
    from types import SimpleNamespace

    from test_gamemaker import package, pc_game

    from pspurp.core import import_game
    from pspurp.core.psp_device import MODELS
    made, ready = (import_game(src, ctx.library) for src in (pc_game(tmp_path / "pc"), package(tmp_path / "ready")))
    data = ctx.library.game_dir(made.id) / "data.win"
    data.write_bytes(data.read_bytes() + b"ROOM" + (13 << 20).to_bytes(4, "little") + bytes(13 << 20))
    ctx.library_changed.emit()
    ctx.psp_info = SimpleNamespace(model=MODELS[0])
    pages = {rec.id: GameDetailDialog(ctx, rec.id, None) for rec in (made, ready)}
    for page in pages.values():
        qtbot.addWidget(page)
    assert hasattr(pages[made.id], "controls_btn") and not hasattr(pages[ready.id], "controls_btn")
    level, text, _ = pages[made.id]._memory_row()
    assert level == "warn" and "PSP-1000" in text and pages[ready.id]._memory_row() is None


def test_detail_and_sync_and_export(ctx, qtbot, tmp_path):
    from pspurp.core import import_game
    rec = import_game(make_game(tmp_path / "src2", "Sync Quest", full_package=True), ctx.library)
    ctx.library_changed.emit()
    # detail dialog: title edit + icon crop apply
    d = GameDetailDialog(ctx, rec.id, None)
    qtbot.addWidget(d)
    d.show()
    d.title_edit.setText("Sync Quest II")
    d._save_title()
    assert ctx.library.get(rec.id).title == "Sync Quest II"
    assert d.crop.image is not None
    d._apply_icon()
    assert ctx.library.get(rec.id).icon_box is not None
    d.close()
    # fake memory stick
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    plan = plan_two_way(ctx.library, card_root, Layout.PER_GAME)
    s = SyncDialog(ctx, plan, None)
    qtbot.addWidget(s)
    s.show()
    assert s.game_checks[rec.id].isChecked() and s.start_btn.isEnabled()
    with qtbot.waitSignal(ctx.card_contents_changed, timeout=60000):
        s._start()
    assert s.result is not None and not s.result.failed
    assert (card_root / "PSP" / "GAME" / rec.folder / "EBOOT.PBP").exists()
    from pspurp.core import card_status
    assert card_status(ctx.library, card_root, Layout.PER_GAME).games[rec.id].state == SyncState.SYNCED
    # export as zip on a worker
    e = ExportDialog(ctx, None)
    qtbot.addWidget(e)
    e.zip_rb.setChecked(True)
    e.as_zip = True
    e.dest = tmp_path / "out.zip"
    from pspurp.core import export_for_psp
    from pspurp.ui.jobs import Job
    e.job = Job(export_for_psp, ctx.library, [rec.id], e.dest, Layout.PER_GAME, as_zip=True)
    e.job.finished_ok.connect(e._done)
    with qtbot.waitSignal(e.job.finished_ok, timeout=60000):
        e.job.start()
    qtbot.waitUntil(lambda: e.stack.currentIndex() == 2, timeout=5000)
    assert (tmp_path / "out.zip").exists()


def test_detail_remove_waits_for_a_busy_game(ctx, qtbot, tmp_path, monkeypatch):
    from pspurp.core import import_game
    from pspurp.ui import game_detail
    rec = import_game(make_game(tmp_path / "g", "Busy Quest"), ctx.library)
    d = GameDetailDialog(ctx, rec.id, None)
    qtbot.addWidget(d)
    assert d.remove_btn.isEnabled()
    ctx.set_busy(rec.id, True)                      # an update / rebuild / RTP fill works in its folder
    assert not d.remove_btn.isEnabled() and "Being worked on" in d.remove_btn.toolTip()
    asked = []
    monkeypatch.setattr(game_detail, "confirm", lambda *a, **k: asked.append(a) or True)
    d._remove()
    assert not asked and rec.id in ctx.library
    ctx.set_busy(rec.id, False)
    assert d.remove_btn.isEnabled() and not d.remove_btn.toolTip()
    # a file error is a message, not an unhandled exception
    shown = []
    monkeypatch.setattr(game_detail, "show_error", lambda _w, msg, **k: shown.append(msg))
    monkeypatch.setattr(ctx.library, "remove", lambda _gid: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    d._remove()
    assert shown and "permission denied" in shown[0] and "Errno" not in shown[0] and not d.removed


def test_export_skips_freed_games_and_names_a_failure(ctx, qtbot, tmp_path):
    from pspurp.core import import_game, storage
    a = import_game(make_game(tmp_path / "a", "Here Quest"), ctx.library)
    b = import_game(make_game(tmp_path / "b", "Away <Quest>"), ctx.library)
    ctx.library.get(b.id).files_state = storage.NONE        # its files were freed
    e = ExportDialog(ctx, None, preselect=[a.id, b.id])
    qtbot.addWidget(e)
    assert e.selected_ids() == [a.id]
    away = next(e.list.item(i) for i in range(e.list.count()) if e.list.item(i).data(Qt.ItemDataRole.UserRole) == b.id)
    assert not (away.flags() & Qt.ItemFlag.ItemIsEnabled) and away.toolTip() == storage.needs_files_tip(b)
    e._set_all(False)
    e._set_all(True)
    assert e.selected_ids() == [a.id]          # Select all leaves it unticked
    e._failed("The memory stick is full.", "")
    assert e.done_title.text() == "Export didn't finish" and e.back_btn.isVisibleTo(e)
    e.back_btn.click()
    assert e.stack.currentIndex() == 0
    e.as_zip = False
    e._done(tmp_path / "<out>")
    assert e.done_title.text() == "Export finished" and not e.back_btn.isVisibleTo(e)
    assert "&lt;out&gt;" in e.steps.text()


def test_psp_page_picks_manual_card(ctx, qtbot, tmp_path):
    card_root = tmp_path / "card2"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.settings.last_card = str(card_root)
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    qtbot.waitUntil(lambda: ctx.card is not None, timeout=10000)
    assert Path(ctx.card.root) == card_root
    assert win.psp.stack.currentWidget() is win.psp.body


def test_choose_location_warns_when_not_a_memory_stick(ctx, qtbot, tmp_path, monkeypatch):
    from pspurp.ui import psp_page
    plain = tmp_path / "Documents"
    plain.mkdir()
    asked = []
    answers = iter([False])
    monkeypatch.setattr(psp_page.QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: str(plain)))
    monkeypatch.setattr(psp_page, "confirm", lambda parent, title, *a, **k: asked.append(title) or next(answers))
    page = psp_page.PspPage(ctx)
    qtbot.addWidget(page)
    page._choose()                                   # warning shown, user cancels: nothing created
    assert asked == ["This doesn't look like a PSP memory stick"]
    assert not (plain / "PSP").exists() and page.manual is None
    answers = iter([True, True])                    # continue anyway, then create PSP/
    asked.clear()
    page._choose()
    assert asked == ["This doesn't look like a PSP memory stick", "Create the PSP folder?"]
    assert (plain / "PSP" / "GAME").is_dir() and Path(page.manual.root) == plain
    assert Path(ctx.card.root) == plain


# ---------------------------------------------------------------- Discover (itch.io), no network
def _feed_http():
    from test_itch import FakeHttp
    from pspurp.core import itch
    fix = Path(__file__).parent / "fixtures"
    win = (fix / "itch_easyrpg_windows.xml").read_bytes()
    allp = (fix / "itch_rm2003_all.xml").read_bytes()
    return FakeHttp({   # default = all platforms; "Windows downloads only" adds the platform segment
        ("GET", itch.SOURCES[0].url(1, True)): paged({1: win}),
        ("GET", itch.SOURCES[1].url(1, False)): paged({1: allp}),
    })


EMPTY_FEED = b"<rss><channel><title>empty</title></channel></rss>"


def paged(pages: dict):
    """FakeHttp route serving ``?page=N`` from ``pages`` (an empty feed for pages not listed)."""
    def route(url, _params, _data):
        n = int(url.split("page=")[1]) if "page=" in url else 1
        return (200, pages.get(n, EMPTY_FEED))
    return route


def test_discover_page_browses_feed_and_shows_details(ctx, qtbot, monkeypatch):
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage, ROLE_GAME
    monkeypatch.delenv("PSPURP_ITCH_CLIENT_ID", raising=False)
    ctx.itch_http = _feed_http()
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    assert page.stack.currentWidget() is page.view
    # a full page: the next one is fetched in the background and turns out empty → the list is complete
    qtbot.waitUntil(lambda: page.status.text() == "All 36 games", timeout=10000)
    # select the first game: details show, not signed in → the primary button asks to sign in
    idx = page.proxy.index(0, 0)
    page.view.setCurrentIndex(idx)
    g = idx.data(ROLE_GAME)
    assert page.details.isVisible() and page.details.title.text() == g.title
    assert page.details.primary.text() == "Sign in to download"
    assert page.details.price_chip.text() == "Free" and page.details.support_btn.isVisible()
    # search narrows the loaded list
    page.search.setText("yandere")
    assert 0 < page.proxy.rowCount() < 36 and "match" in page.status.text()
    page.search.setText(g.title)                         # one game: "matches", never "1 game match"
    assert page.proxy.rowCount() == 1 and page.status.text() == "1 of 36 games matches"
    assert page.owned_btn.text() == "Your itch.io games" and page.owned_btn.toolTip()
    page.search.setText("zzzz-nothing")
    # the list is complete, so the search can't load more: "No games found" + open itch.io search
    assert page.stack.currentWidget() is page.no_results
    assert page.search_status.isVisible() and "zzzz-nothing" in page.search_status_label.text()
    page.search.setText("")
    assert not page.search_status.isVisible()
    # the RPG Maker 2003 list (Windows only here): browser-only games download too (EasyRPG web builds);
    # games with no Windows download and no browser version are greyed out
    page.windows_only.setChecked(True)
    page.select_source("rm2003")
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    browser_only = [x for x in page.model.games if x.browser_only]
    assert browser_only
    page.view.setCurrentIndex(page.proxy.index(page.model.games.index(browser_only[0]), 0))
    assert page.details.primary.isVisible() and page.details.state_chip.text() == "Browser version"
    assert "browser version" in page.details.note.text()
    # a browser-only LÖVE / PICO-8 game: the web export is converted, said in one small note
    from pspurp.ui.discover_page import WEB_EXPORT_CHIP
    saved_tags = browser_only[0].tags
    browser_only[0].tags = ["pico-8"]
    page.details.show_game(browser_only[0])
    assert page.details.state_chip.text() == WEB_EXPORT_CHIP and "PICO-8 game" in page.details.note.text()
    browser_only[0].tags = saved_tags
    page.details.show_game(browser_only[0])
    # a game that lists platforms but none PSPURP can use is greyed out (games with no platform flags at
    # all — ROMs, carts — are downloadable, so the fixture may hold none of these)
    none = next((x for x in page.model.games if x.platforms and not x.downloadable), None)
    if none is not None:
        page.view.setCurrentIndex(page.proxy.index(page.model.games.index(none), 0))
        assert not page.details.primary.isVisible() and page.details.state_chip.text() == "No Windows download"
    assert all(x.downloadable for x in page.model.games if not x.platforms)
    assert not page.details.exp_note.isVisible()   # not a LÖVE list, no LÖVE tag
    # a remembered engine verdict greys the card and disables the download with the reason
    itch.remember_verdict(browser_only[0], "Unreal Engine")
    page.model.refresh_verdicts()
    other = next(x for x in page.model.games if x is not browser_only[0])
    page.view.setCurrentIndex(page.proxy.index(page.model.games.index(other), 0))   # select something else first
    page.view.setCurrentIndex(page.proxy.index(page.model.games.index(browser_only[0]), 0))
    assert page.details.state_chip.text() == "Unreal Engine – won't run on PSP" and not page.details.primary.isEnabled()
    assert "modern PCs" in page.details.note.text()
    # after a failed download the warning box holds the reason: it is not repeated as body text
    from pspurp.ui.download_queue import FAILED, DownloadItem
    detect_msg = "PAUSED is an Unreal Engine game. It's made for modern PCs."
    ctx.downloads.items.append(DownloadItem(browser_only[0], itch.Upload(1, "paused.zip"), state=FAILED, error=detect_msg))
    ctx.downloads.changed.emit()
    assert page.details.banner.isVisibleTo(page.details) and detect_msg in page.details.banner.text.text()
    assert not page.details.note.text() and not page.details.note.isVisibleTo(page.details)
    # a list that fails to load shows the friendly error state
    page.windows_only.setChecked(False)
    page.select_source("rm2000")
    qtbot.waitUntil(lambda: page.stack.currentWidget() is page.error, timeout=10000)
    # "Your itch games" without a sign-in → prompt; sign-in not set up → explains, stays signed out
    page.select_source("owned")
    assert page.stack.currentWidget() is page.sign_in_prompt
    assert not ctx.itch_signed_in


def test_discover_infinite_scroll_and_filters(ctx, qtbot):
    from test_itch import FakeHttp
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    fix = Path(__file__).parent / "fixtures"
    easy = itch.SOURCES[0]
    http = FakeHttp({
        ("GET", easy.url(1, True)): paged({1: (fix / "itch_easyrpg_windows.xml").read_bytes(),
                                     2: (fix / "itch_rm2003_all.xml").read_bytes()}),   # page 2: 36 items, 3 known
    })
    ctx.itch_http = http
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.prefetch_limit = 0   # only scrolling (or an unfilled view) loads more
    page.resize(1000, 650)
    page.show()
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    sb = page.view.verticalScrollBar()
    qtbot.waitUntil(lambda: sb.maximum() > 0, timeout=5000)   # 36 cards don't fit → no automatic fetch
    qtbot.wait(500)
    calls = lambda n: [c for c in http.calls if c[1] == easy.url(n, True)]  # noqa: E731
    assert page.model.rowCount() == 36 and not calls(2) and page.status.text() == "36 games so far…"
    assert not page.more_indicator.isVisible()
    sb.setValue(sb.maximum())   # scroll to the bottom → page 2
    qtbot.waitUntil(lambda: page.model.rowCount() == 69, timeout=10000)
    sb.setValue(sb.maximum())
    sb.setValue(sb.maximum() - 10)   # scrolling about while a fetch is in flight doesn't start another
    qtbot.waitUntil(lambda: page.status.text() == "All 69 games", timeout=10000)
    assert len(calls(2)) == 1 and len(calls(3)) == 1 and not page.more_indicator.isVisible()
    # filters build a new feed URL, reset paging and show the empty state when nothing matches
    page.price_box.setCurrentIndex(page.price_box.findData("free"))
    page.genre_box.setCurrentIndex(page.genre_box.findData("adventure"))
    qtbot.waitUntil(lambda: not page.busy(), timeout=10000)
    n = len(http.calls)
    page.other_tag.setText("Horror!")
    page.other_tag.returnPressed.emit()
    assert page.tag_chips["horror"].isChecked() and page.clear_btn.isVisible()
    qtbot.waitUntil(lambda: page.stack.currentWidget() is page.no_match, timeout=10000)
    assert len(http.calls) == n          # tags never fetch itch's tag lists (no index here: nothing to match)
    assert ctx.settings.extra["discover_filters"]["tags"] == ["horror"]
    page.no_match.button.click()
    assert not page.clear_btn.isVisible() and page.model.rowCount() == 69   # the unfiltered list is kept
    assert page.stack.currentWidget() is page.view


def test_discover_marks_library_games_and_owned_list(ctx, qtbot, tmp_path):
    from test_itch import FakeHttp, OWNED_P1
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    src = make_game(tmp_path / "src", "Owned Quest")
    from pspurp.core import import_game
    rec = import_game(src, ctx.library)
    rec.itch_url = "https://dev.itch.io/paid-one"
    ctx.library.save()
    http = _feed_http()
    http.routes[("GET", itch.API_BASE + "/profile/owned-keys")] = (200, OWNED_P1)
    http.routes[("GET", itch.API_BASE + "/profile")] = (200, {"user": {"id": 1, "username": "lead", "display_name": "Lead"}})
    ctx.itch_http = http
    ctx.itch_token = "TOK"
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: ctx.itch_user is not None, timeout=10000)
    assert "Signed in as Lead" in page.account.who.text()
    page.select_source("owned")
    qtbot.waitUntil(lambda: page.model.rowCount() == 2, timeout=10000)
    assert page.status.text() == "All 2 games" and not page.filters_box.isVisible() and page.filters_hint.isVisible()
    paid = page.model.games[0]
    assert page.model.library_record(paid) is not None and page.model.library_record(page.model.games[1]) is None
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert page.details.primary.text() == "Already in your library" and not page.details.primary.isEnabled()
    # signing out clears the list and shows the prompt again
    http.routes[("POST", itch.REVOKE_URL)] = (200, b"")
    page.account.logout()
    assert not ctx.itch_signed_in and page.stack.currentWidget() is page.sign_in_prompt
    assert itch.load_token() is None


def test_settings_has_itch_account_card(ctx, qtbot):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    assert win.settings.itch_account.sign_in.isVisibleTo(win.settings)
    assert [b.text().strip() for b in win.nav][1] == "Discover"


def test_psp_page_hears_the_classic_pages_repair_and_card_reader(ctx, qtbot, tmp_path):
    """The repair runs in the hidden classic page: the PSP page shows it (busy chip, no Repair…). A memory stick
    picked by hand is a card reader there (Eject, no "Back to link")."""
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.psp.repair_started.emit()
    assert "Repairing" in win.device.busy_action and win.psp_hub.repairing
    win.psp.repair_ended.emit()
    assert win.device.busy_action == "" and not win.psp_hub.repairing
    assert not win._card_is_reader()                             # no memory stick open
    root = tmp_path / "stick"
    (root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(root))
    assert not win._card_is_reader()
    win.psp.manual = card_from_path(root)
    assert win._card_is_reader()
def test_check_now_answers_while_the_startup_check_runs_and_never_stacks_dialogs(ctx, qtbot, monkeypatch):
    import threading
    from pspurp.core import UpdateCheck
    from pspurp.ui import main_window as mw
    from pspurp.ui.updates_dialog import UpdatesDialog
    gate = threading.Event()
    monkeypatch.setattr(mw, "check_for_updates", lambda: (gate.wait(10), UpdateCheck())[1])
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    btn = win.settings.check_now_btn
    win.check_updates()                               # the quiet start-up check
    win.settings.check_updates_requested.emit()       # Check now while it runs: used to be swallowed
    assert not btn.isEnabled() and btn.text() == "Checking…"
    gate.set()
    qtbot.waitUntil(lambda: win.update_job is None)
    assert win._updates_dialog is not None and win._updates_dialog.isVisible()
    assert btn.isEnabled() and btn.text() == "Check now"
    for _ in range(2):                                # again: the answer replaces the open dialog
        win.settings.check_updates_requested.emit()
        qtbot.waitUntil(lambda: win.update_job is None)
    assert sum(d.isVisible() for d in win.findChildren(UpdatesDialog)) == 1
    win.check_updates()                               # quiet check, nothing new: no dialog of its own
    qtbot.waitUntil(lambda: win.update_job is None)
    assert sum(d.isVisible() for d in win.findChildren(UpdatesDialog)) == 1


def test_updates_dialog_after_the_engine_update(ctx, qtbot):
    """No dead "Update the player" button and no "Updates available" headline once the only update is in; the PSP
    side is called the player, as on the game page (engine = the game's maker tool, as in Discover)."""
    from pspurp.core import UpdateCheck
    from pspurp.core.updates import Release
    from pspurp.ui.updates_dialog import UpdatesDialog
    dlg = UpdatesDialog(ctx, UpdateCheck(engine=Release("e2", "Engine 2", "", "")), None)
    qtbot.addWidget(dlg)
    assert dlg.title.text() == "Updates available" and dlg.engine_btn.isVisibleTo(dlg)
    assert dlg.engine_btn.text() == "Update the player"
    dlg._engine_done(None)
    assert not dlg.engine_btn.isVisibleTo(dlg) and dlg.title.text() == "You're up to date"
    assert dlg.engine_result.headline.text() == "Player updated"


@pytest.mark.parametrize("dark", [False, True])
def test_unticked_boxes_are_visible(dark):
    """An unticked checkbox / radio outline keeps 3:1 against the card and the window (it was ~1.9:1)."""
    from PySide6.QtGui import QColor
    t = theme.DARK if dark else theme.LIGHT

    def lum(c: str) -> float:
        q = QColor(c)
        f = [(v / 255) / 12.92 if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4
             for v in (q.red(), q.green(), q.blue())]
        return 0.2126 * f[0] + 0.7152 * f[1] + 0.0722 * f[2]

    def ratio(a: str, b: str) -> float:
        la, lb = sorted((lum(a), lum(b)), reverse=True)
        return (la + 0.05) / (lb + 0.05)
    edge = theme.indicator_edge(t)
    assert f"border: 1px solid {edge}; background: {t.surface}" in theme.stylesheet(t)
    assert ratio(edge, t.surface) >= 3 and ratio(edge, t.window) >= 3


@pytest.mark.parametrize("dark", [False, True])
def test_disabled_danger_button_looks_disabled(qtbot, qapp, dark):
    """#Danger beat :disabled in the style sheet: a disabled Delete still had its red text, so it looked usable
    next to greyed-out neighbours (Saves, controls presets, shared presets)."""
    from PySide6.QtGui import QColor
    from pspurp.ui.widgets import button
    theme.apply(qapp, dark=dark)
    want = QColor(theme.tokens().danger)

    def red_pixels(enabled: bool) -> int:
        b = button("Delete backup", kind="Danger")
        qtbot.addWidget(b)
        b.setEnabled(enabled)
        b.resize(b.sizeHint())
        img = b.grab().toImage()
        near = lambda c: abs(c.red() - want.red()) + abs(c.green() - want.green()) + abs(c.blue() - want.blue()) < 60
        return sum(near(img.pixelColor(x, y)) for x in range(img.width()) for y in range(img.height()))

    try:
        assert red_pixels(True) > 20
        assert red_pixels(False) == 0
    finally:
        theme.apply(qapp, dark=False)


def test_indicator_png_is_what_was_drawn(tmp_path):
    """The radio / tick pictures are plain-zlib PNGs: Qt reads back the same pixels, @2x is each pixel doubled."""
    from PySide6.QtGui import QColor, QImage
    rows = theme._radio_pixels("#102030", "#ffffff", "#ff0000")
    for scale in (1, 2):
        p = tmp_path / f"r{scale}.png"
        p.write_bytes(theme._png(rows, scale))
        img = QImage(str(p))
        assert (img.width(), img.height()) == (14 * scale, 14 * scale)
        assert img.pixelColor(0, 0).alpha() == 0                             # outside the circle: see-through
        assert img.pixelColor(5 * scale, 0).name() == "#102030"              # the ring
        assert img.pixelColor(2 * scale, 5 * scale).name() == "#ffffff"      # inside, not the dot
        assert img.pixelColor(7 * scale, 7 * scale).name() == "#ff0000"      # the dot
    assert theme._radio_pixels("#102030", "#ffffff", None)[7][7] == "#ffffff"


@pytest.mark.parametrize("dark", [False, True])
def test_radio_looks_different_from_a_checkbox(qtbot, qapp, dark):
    """B-X1: a radio is a stepped-pixel circle with a dot, a checkbox a square (with a tick when ticked): picked
    radios read as squares before, so "one of" looked like "any of"."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QCheckBox, QRadioButton, QStyle, QStyleOptionButton, QVBoxLayout, QWidget
    before = theme.tokens()
    theme.apply(qapp, dark=dark)
    t = theme.tokens()
    try:
        assert all(f'url("{p}")' in theme.stylesheet(t) for p in theme.indicator_images(t).values())
        host = QWidget()
        qtbot.addWidget(host)
        lay = QVBoxLayout(host)
        rb, cb = QRadioButton("One of"), QCheckBox("Any of")
        rb.setChecked(True)
        cb.setChecked(True)
        lay.addWidget(rb)
        lay.addWidget(cb)
        host.show()
        qtbot.waitExposed(host)

        def indicator(w, element):
            opt = QStyleOptionButton()
            opt.initFrom(w)
            r = w.style().subElementRect(element, opt, w)
            return w.grab().toImage(), r

        def close(c: QColor, want: str) -> bool:
            q = QColor(want)
            return abs(c.red() - q.red()) + abs(c.green() - q.green()) + abs(c.blue() - q.blue()) < 40

        img, r = indicator(rb, QStyle.SubElement.SE_RadioButtonIndicator)
        assert (r.width(), r.height()) == (14, 14)
        assert not close(img.pixelColor(r.left(), r.top()), t.edge)          # round: no frame in the corner
        assert close(img.pixelColor(r.left() + 6, r.top()), t.edge)          # the ring's top run
        assert close(img.pixelColor(r.center()), t.accent)                   # the dot
        img, r = indicator(cb, QStyle.SubElement.SE_CheckBoxIndicator)
        assert close(img.pixelColor(r.left(), r.top()), t.edge)              # square: the frame reaches the corner
        assert close(img.pixelColor(r.left() + 7, r.top() + 7), t.accent_text)   # the tick on the accent fill
    finally:
        theme.apply(qapp, dark=before.dark)


def test_warning_labels_follow_a_theme_switch(ctx, qtbot, qapp):
    """The RTP download error (Settings) and the unmapped-controls warning (game details) took the warn colour once
    from a per-widget style sheet: after a theme switch they kept the old theme's orange."""
    from PySide6.QtGui import QColor
    from pspurp.ui.settings_page import SettingsPage
    from pspurp.ui.widgets import warn_label
    theme.apply(qapp, dark=False)
    light = QColor(theme.tokens().warn)
    lb = warn_label("WARNING WARNING")
    qtbot.addWidget(lb)
    lb.resize(lb.sizeHint())
    lb.show()
    page = SettingsPage(ctx)
    qtbot.addWidget(page)
    assert page.rtp_error.objectName() == "Warn"

    def pixels(want: QColor) -> int:
        img = lb.grab().toImage()
        near = lambda c: abs(c.red() - want.red()) + abs(c.green() - want.green()) + abs(c.blue() - want.blue()) < 40
        return sum(near(img.pixelColor(x, y)) for x in range(img.width()) for y in range(img.height()))

    try:
        assert pixels(light) > 20
        theme.apply(qapp, dark=True)
        dark = QColor(theme.tokens().warn)
        assert pixels(dark) > 20 and pixels(light) == 0
    finally:
        theme.apply(qapp, dark=False)


def test_saves_page_empty_states_and_a_removed_last_game(ctx, qtbot, tmp_path):
    """An empty Backups list said nothing; after the last game was removed the page still pointed at it (its title,
    an enabled "Back up" with a memory stick); tooltips counted "1 backup(s)" for every game on each reload."""
    from pspurp.core import import_game
    from pspurp.ui.saves_page import SavesPage
    rec = import_game(make_game(tmp_path / "src", "Save Quest"), ctx.library)
    page = SavesPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 600)
    page.show()
    assert page.current == rec.id and page.game_title.text() == "Save Quest"
    assert page.no_backups.isVisible() and not page.backups.isVisible()
    assert "Connect the PSP" in page.no_backups.text()
    item = page.games.item(0)
    assert item.toolTip() == "Save Quest\nNo backups yet"
    one = ctx.library.saves_dir(rec.id) / "20261201-101500"
    one.mkdir(parents=True)
    (one / "Save01.lsd").write_bytes(b"x")
    ctx.library_changed.emit()
    assert page.backups.isVisible() and not page.no_backups.isVisible()
    assert page.backups.item(0).text().endswith("·   1 file")
    assert page.games.item(0).toolTip() == "Save Quest\n1 backup"
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    ctx.library.remove(rec.id)
    ctx.library_changed.emit()
    assert page.current is None and page.game_title.text() == "" and page.backups.count() == 0
    assert not page.backup_btn.isEnabled() and not page.restore_btn.isEnabled()


def test_saves_page_over_the_link_points_to_usb_drive_mode(ctx, qtbot, tmp_path):
    """Over the link there is no memory stick folder: the page said "No memory stick connected" while the sidebar
    said connected. Now it says what's needed and offers USB drive mode (USB link only: WiFi has no cable)."""
    from pspurp.core import import_game
    from pspurp.ui.saves_page import SavesPage
    import_game(make_game(tmp_path / "src", "Save Quest"), ctx.library)
    page = SavesPage(ctx)
    qtbot.addWidget(page)
    page.show()
    assert "No memory stick connected" in page.card_note.text() and not page.usb_btn.isVisible()
    state = ["usb"]
    page.link_state = lambda: state[0]
    page.link_changed()
    assert "Connected over the link" in page.card_note.text() and "USB drive mode" in page.card_note.text()
    assert page.usb_btn.isVisible() and not page.backup_btn.isEnabled() and not page.backup_all_btn.isEnabled()
    assert "USB drive mode" in page.no_backups.text()
    asked = []
    page.usb_drive_requested.connect(lambda: asked.append(1))
    page.usb_btn.click()
    assert asked == [1]
    state[0] = "wifi"
    page.link_changed()
    assert "WiFi link" in page.card_note.text() and not page.usb_btn.isVisible()
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    state[0] = "usb"
    ctx.set_card(card_from_path(card_root))                 # a stick is open: the link doesn't matter
    assert page.card_note.text().startswith("Memory stick:") and not page.usb_btn.isVisible()
    assert page.backup_btn.isEnabled()


def test_saves_page_backs_up_and_restores_over_the_link(ctx, qtbot, tmp_path, monkeypatch):
    """B-P1 (a): over the link the page backs up and restores one game's saves itself (the pending core lends the
    PSP: card_session), asks before replacing like on a stick; no "needs USB drive mode" note, no USB button."""
    import time
    from pspurp.core import import_game, sync
    from pspurp.core.pending import PendingChanges
    from pspurp.ui import saves_page
    from pspurp.ui.saves_page import SavesPage
    from test_pending import connect
    from test_twoway import game_src
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    sync.run_sync(sync.plan_sync(ctx.library, card_root, Layout.PER_GAME, [a.id]))
    ad = card_root / "PSP" / "GAME" / "AlphaGame"
    (ad / "Save01.lsd").write_bytes(b"one")
    os.utime(ad / "Save01.lsd", (time.time() - 3600,) * 2)
    s = Settings()
    s.layout, s.home_menu = Layout.PER_GAME, None
    core = PendingChanges(ctx.library, s)
    try:
        page = SavesPage(ctx)
        qtbot.addWidget(page)
        page.resize(1280, 800)                    # a window's room (a squeezed page overlaps its rows)
        page.show()
        page.link_state = lambda: "usb"
        page.link_core = lambda: core
        page.link_changed()                       # not connected yet: the old note and its USB button
        assert "USB drive mode" in page.card_note.text() and page.usb_btn.isVisible()
        connect(core, card_root)
        page.link_changed()
        assert page.card_note.text() == "PSP connected over the link." and not page.usb_btn.isVisible()
        assert page.backup_btn.isEnabled() and page.backup_all_btn.isEnabled()
        assert page.on_card.text() == "1 save file on the PSP when PSPURP last read it."   # the shadow, not "now"
        assert "USB drive mode" not in page.no_backups.text()
        infos, info_texts, asked = [], [], []
        monkeypatch.setattr(saves_page, "show_info",
                            lambda parent, title, msg="", *a, **k: (infos.append(title), info_texts.append(msg)))
        monkeypatch.setattr(saves_page, "confirm", lambda parent, title, *a, **k: asked.append(title) or True)
        assert not page.backup_note.isVisible()
        qtbot.wait(30)                            # the relayout after the USB button went
        list_y, title_y = page.split.y(), page.backups.mapTo(page, page.backups.rect().topLeft()).y()
        with core._lock:
            core._working = True                  # the worker is in a long round (a full card read)
        page.backup_btn.click()
        qtbot.waitUntil(lambda: page.backup_note.isVisible() and
                        page.backup_note.message().startswith("Waiting for the PSP"), timeout=5000)
        # next to the button that started it, in its own reserved room: nothing below moves
        note, btn = page.backup_note.geometry(), page.backup_btn.geometry()
        assert abs(note.center().y() - btn.center().y()) <= 2 and note.left() >= btn.right()
        assert page.split.y() == list_y and page.backups.mapTo(page, page.backups.rect().topLeft()).y() == title_y
        assert "Waiting for the PSP" in page.backup_note.text() and "Waiting" in page.backup_note.toolTip()
        assert not page.all_note.isVisible() and not page.restore_note.isVisible()
        # one save job at a time: a second one would only hear "wait until the sync has finished"
        assert not page.backup_btn.isEnabled() and not page.backup_all_btn.isEnabled()
        assert not page.restore_btn.isEnabled()
        with core._lock:
            core._working = False
            core._cv.notify_all()
        qtbot.waitUntil(lambda: page.backups.count() == 1, timeout=15000)
        qtbot.waitUntil(lambda: not page.backup_note.isVisible(), timeout=5000)
        assert page.restore_btn.isEnabled() and page.backup_all_btn.isEnabled() and page.backup_btn.isEnabled()
        (ad / "Save01.lsd").write_bytes(b"changed on the psp")
        page.restore_btn.click()
        qtbot.waitUntil(lambda: "Saves restored" in infos, timeout=15000)
        qtbot.waitUntil(page.backup_all_btn.isEnabled, timeout=5000)   # back when that job's thread has ended
        assert asked == ["Replace the saves on the PSP?"]
        assert (ad / "Save01.lsd").read_bytes() == b"one"
        # Back up all: a game that couldn't be read is named, the rest are backed up
        errors = []
        monkeypatch.setattr(saves_page, "show_error",
                            lambda parent, msg, details="", **k: errors.append((msg, details, k.get("title"))))
        real = saves_page.backup_all

        def one_fails(lib, card):
            out = real(lib, card)
            out.failed["gone-id"] = "Couldn't read 1 save file(s) from the PSP (x: read error)."
            return out

        monkeypatch.setattr(saves_page, "backup_all", one_fails)
        page.backup_all_btn.click()
        qtbot.waitUntil(lambda: bool(errors), timeout=15000)
        msg, details, title = errors[0]
        assert msg.startswith("Couldn't back up the saves of gone-id. Saves of 1 game were copied") and \
            "read error" in details
        assert title == "Backed up 1 of 2 games" and "Check the connection" in msg   # a partial success
        qtbot.waitUntil(lambda: page.backup_all_btn.isEnabled() and not page.all_note.isVisible(), timeout=5000)
        # no saves for the game: said of the PSP, not of a memory stick
        (ad / "Save01.lsd").unlink()
        page.backup_btn.click()
        qtbot.waitUntil(lambda: "No saves to back up" in infos, timeout=15000)
        assert info_texts[infos.index("No saves to back up")] == "There are no save files for this game on the PSP."
        qtbot.waitUntil(lambda: page.backup_btn.isEnabled(), timeout=5000)
        page.link_state = lambda: "wifi"          # the WiFi link: the same path
        page.link_changed()
        assert page.card_note.text() == "PSP connected over the WiFi link." and page.backup_btn.isEnabled()
    finally:
        core.close()


def test_saves_page_partial_backup_all_on_a_mounted_stick(ctx, qtbot, tmp_path, monkeypatch):
    """Run51 review #5: a partial Back up all is titled by what it did ("Backed up N of M games"), and a mounted
    stick (USB drive mode, a reader) gets no "check the connection" advice; all failed: "That didn't work"."""
    from pspurp.core import import_game
    from pspurp.core.saves import BackupAll
    from pspurp.ui import saves_page
    from pspurp.ui.saves_page import SavesPage
    recs = [import_game(make_game(tmp_path / f"src{i}", f"Game {i}"), ctx.library) for i in range(3)]
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    page = SavesPage(ctx)
    qtbot.addWidget(page)
    page.show()
    results = []

    def fake(lib, root):
        out = BackupAll()
        for rec, (ok, why) in zip(recs, results.pop(0)):
            if why:
                out.failed[rec.id] = why
            else:
                out[rec.id] = object() if ok else None
        return out

    errors, infos = [], []
    monkeypatch.setattr(saves_page, "backup_all", fake)
    monkeypatch.setattr(saves_page, "show_error",
                        lambda parent, msg, details="", **k: errors.append((msg, details, k.get("title"))))
    monkeypatch.setattr(saves_page, "show_info", lambda parent, title, msg="": infos.append((title, msg)))
    results.append([(True, ""), (True, ""), (False, "x: read error")])
    page.backup_all_btn.click()
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)
    msg, details, title = errors.pop()
    assert title == "Backed up 2 of 3 games"
    assert msg.startswith("Couldn't back up the saves of Game 2. Saves of 2 games were copied into the library.")
    assert "connection" not in msg and "details" in msg and details == "Game 2: x: read error"
    assert "sorted out" not in msg and all(why in msg for why in ("taken out", "full", "read-only"))
    qtbot.waitUntil(page.backup_all_btn.isEnabled, timeout=5000)
    assert not page.all_note.isVisible()            # a stick job has no "waiting for the PSP" phase
    results.append([(False, ""), (False, "a: gone"), (False, "b: gone")])   # nothing backed up
    page.backup_all_btn.click()
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)
    msg, _details, title = errors.pop()
    assert title == "That didn't work" and msg.startswith("Couldn't back up the saves of Game 1, Game 2. ")
    results.append([(False, ""), (False, ""), (False, "")])
    qtbot.waitUntil(page.backup_all_btn.isEnabled, timeout=5000)
    page.backup_all_btn.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=5000)
    assert infos[-1] == ("Backup finished", "No saves were found on the memory stick for your games.")


def test_saves_page_job_notes_keep_their_room(ctx, qtbot, tmp_path):
    """The job notes sit next to their buttons with their space reserved: showing one moves nothing; the head's
    note keeps to the button's width (the short form, the whole text in the tooltip)."""
    from pspurp.core import import_game
    from pspurp.core.pending import WAIT_FOR_PSP
    from pspurp.ui.saves_page import SavesPage
    import_game(make_game(tmp_path / "src", "Save Quest"), ctx.library)
    page = SavesPage(ctx)
    qtbot.addWidget(page)
    page.resize(1280, 800)
    page.show()
    qtbot.waitExposed(page)
    before = {w: w.geometry() for w in (page.split, page.backup_all_btn, page.backup_btn, page.restore_btn,
                                         page.card_note, page.backups, page.no_backups)}
    for note in (page.all_note, page.backup_note, page.restore_note):
        note.show_message(WAIT_FOR_PSP)
    qtbot.wait(50)
    assert {w: w.geometry() for w in before} == before
    assert page.all_note.text().lstrip("◐◓◑◒ ").startswith("Waiting for the PSP")
    assert "(" not in page.all_note.text() and page.all_note.toolTip() == WAIT_FOR_PSP
    assert page.all_note.geometry().right() <= page.backup_all_btn.geometry().right() + 1
    assert page.all_note.geometry().top() >= page.backup_all_btn.geometry().bottom()
    assert page.backup_note.text().endswith(WAIT_FOR_PSP) or page.backup_note.text().endswith("…")
    frame = page.backup_note.text()[0]
    qtbot.waitUntil(lambda: page.backup_note.text()[0] != frame, timeout=2000)   # the spinner turns
    page.backup_note.show_message("")
    assert not page.backup_note.isVisible() and before[page.split] == page.split.geometry()


def test_job_notes_shorten_to_their_gist_not_mid_phrase(ctx, qtbot, tmp_path):
    """A job note that doesn't fit shows what is going on ("Backing up…"), not a cut phrase ("Backing up saves
    from the…"); the whole text stays in the tooltip. Any message, not one string."""
    from pspurp.core import import_game
    from pspurp.ui.saves_page import SavesPage, _JobNote
    assert _JobNote.gist("Backing up saves from the PSP…") == "Backing up…"
    assert _JobNote.gist("Waiting for the PSP… (PSPURP is reading its memory stick)") == "Waiting…"
    assert _JobNote.gist("Restoring saves to the PSP…") == "Restoring…"
    assert _JobNote.gist("Copying, please wait") == "Copying…"
    assert _JobNote.gist("Reading…") == "Reading…" and _JobNote.gist("") == ""
    import_game(make_game(tmp_path / "src", "Save Quest"), ctx.library)
    page = SavesPage(ctx)
    qtbot.addWidget(page)
    page.resize(1280, 800)
    page.show()
    qtbot.waitExposed(page)
    page.games.setCurrentRow(0)
    for width in (1280, page.minimumSizeHint().width()):
        page.resize(width, 800)
        qtbot.wait(30)
        for note in (page.all_note, page.backup_note, page.restore_note):
            for msg in ("Backing up saves from the PSP…", "Restoring the saves of a game with a very long name "
                                                          "onto the memory stick of the PSP…"):
                note.show_message(msg)
                text = note.text()[3:]          # after the spinner frame and its two spaces
                assert note.toolTip() == msg and note.contentsRect().width() > 0, (width, note)
                assert text == msg or text in (msg.split(" (")[0], _JobNote.gist(msg)), (width, text)
                assert note.fontMetrics().horizontalAdvance(note.text()) <= note.contentsRect().width()
                note.show_message("")
    page.all_note.show_message("Backing up saves from the PSP…")
    assert page.all_note.text()[3:] == "Backing up…"     # the head's note sits under the narrow Back up all
    page.all_note.show_message("")


def test_restore_note_moves_under_its_row_when_narrow(ctx, qtbot, tmp_path):
    """The restore note sits between Export and Delete while that room fits "◐  Restoring…"; narrower (the app's
    narrowest window, the page's minimum) it has its own line under the row, reserved for as long as the width
    stays narrow: a restore starting or ending moves nothing at any width, and its note is always readable."""
    from pspurp.core import import_game
    from pspurp.core.pending import WAIT_FOR_PSP
    from pspurp.ui.saves_page import SavesPage
    import_game(make_game(tmp_path / "src", "Save Quest"), ctx.library)
    page = SavesPage(ctx)
    qtbot.addWidget(page)
    page.resize(1280, 800)
    page.show()
    qtbot.waitExposed(page)
    page.games.setCurrentRow(0)
    note = page.restore_note
    for width, under in ((1280, False), (714, True), (page.minimumSizeHint().width(), True), (1280, False)):
        page.resize(width, 800)
        qtbot.wait(30)
        assert (note.parentWidget() is page.restore_under) == under, width
        assert page.restore_under.isVisible() == under and not note.isVisible()
        if not under:      # wide: in the row as before, the row's height unchanged
            assert note.geometry().height() <= page.restore_spot.height()
            assert page.restore_spot.width() >= note.room_for(page.RESTORE_TEXTS)
        before = {w: w.geometry() for w in (page.backups, page.no_backups, page.restore_btn, page.delete_btn,
                                             page.restore_under)}
        for msg in (WAIT_FOR_PSP, "Restoring saves to the PSP…"):
            note.show_message(msg)
            qtbot.wait(30)
            assert note.isVisible() and note.contentsRect().width() >= note.room_for(page.RESTORE_TEXTS), width
            assert note.text()[3:] in (msg, msg.split(" (")[0], note.gist(msg)), (width, note.text())
            assert note.fontMetrics().horizontalAdvance(note.text()) <= note.contentsRect().width()
            assert {w: w.geometry() for w in before} == before, width
        if under:          # its line starts under the Restore button
            pos = note.mapTo(page, note.rect().topLeft())
            btn = page.restore_btn.mapTo(page, page.restore_btn.rect().bottomLeft())
            assert pos.y() > btn.y() and abs(pos.x() - btn.x()) <= 2
        note.show_message("")
        qtbot.wait(30)
        assert not note.isVisible() and {w: w.geometry() for w in before} == before


def test_card_watcher_sync_requests_go_to_the_psp_page(ctx, qtbot, monkeypatch):
    """Repair's "Sync now" and Manage's "Update" opened the old two-way dialog; now the PSP page syncs."""
    from pspurp.ui import psp_model
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    calls = []
    monkeypatch.setattr(psp_model, "sync_games", lambda m, ids: calls.append(("games", ids)))
    monkeypatch.setattr(win, "_sync_from_detail", lambda: calls.append(("all",)))
    win.psp.sync_requested.emit(["abc"])
    assert calls == [("games", ["abc"])] and win.stack.currentWidget() is win.device_page
    win.psp.sync_requested.emit(None)
    assert calls[-1] == ("all",)
    assert win.saves.link_state() == ""                     # nothing connected
    assert win.device.unmounted() == list(win.psp.unmounted)
    seen = []
    win.device.drives_changed.connect(lambda: seen.append(1))
    win.psp._update_mount_ui()
    assert seen


def test_ctrl_f_focuses_the_page_search(ctx, qtbot, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from pspurp.core import import_game
    import_game(make_game(tmp_path / "src", "Find Quest"), ctx.library)   # an empty library has no search box
    ctx.library_changed.emit()
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    win.activateWindow()
    for page, box in ((0, win.library.search), (1, win.discover.search)):
        win.show_page(page)
        qtbot.wait(50)
        box.setText("quest")
        win.setFocus()
        qtbot.keyClick(win, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        assert box.isVisible() and QApplication.focusWidget() is box and box.selectedText() == "quest"
        assert "Search (" in box.toolTip()
        box.clear()
    win.show_page(4)                     # a page without a search: nothing happens, no error
    qtbot.keyClick(win, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)


def test_settings_hides_phoenix_logo_live(ctx, qtbot):
    from pspurp.core.settings import Settings
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    assert win.brand_logo.isVisibleTo(win)
    win.settings.show_logo_cb.setChecked(False)
    assert not win.brand_logo.isVisibleTo(win)
    assert Settings.load().show_logo is False
    win.settings.show_logo_cb.setChecked(True)
    assert win.brand_logo.isVisibleTo(win) and ctx.settings.show_logo


def test_psp_page_offers_to_open_unmounted_stick(ctx, qtbot, monkeypatch):
    from pspurp.core.card import UnmountedDrive
    import pspurp.ui.psp_page as P
    monkeypatch.setattr(P, "scan_drives", lambda: ([], []))
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    drive = UnmountedDrive("/dev/sdz1", "PSP", 4_000_000_000, "vfat")
    win.psp._scan_done(([], [drive]))
    assert win.psp.stack.currentWidget() is win.psp.found
    assert win.psp.found.button.isEnabled()
    mounted = []
    monkeypatch.setattr(P, "mount_drive", lambda dev: mounted.append(dev) or Path("/nonexistent"))
    monkeypatch.setattr(P, "show_error", lambda *a, **k: None)
    win.psp._mount_first()
    qtbot.waitUntil(lambda: win.psp.mount_job is None, timeout=5000)
    assert mounted == ["/dev/sdz1"]


def test_two_way_sync_dialog_sections_and_toggles(ctx, qtbot, tmp_path):
    """PC → PSP and PSP → PC sections, save clash with flip, PSP-only game, section/global tri-states."""
    import os
    import time
    from pspurp.core import Direction, import_game, saves
    from pspurp.core.sync import plan_sync, run_sync
    from test_twoway import game_src, hand_copy, own_backups
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    run_sync(plan_sync(ctx.library, card_root, Layout.PER_GAME, [a.id]))
    ad = card_root / "PSP" / "GAME" / "AlphaGame"
    (ad / "Save01.lsd").write_bytes(b"old")
    os.utime(ad / "Save01.lsd", (time.time() - 3600,) * 2)
    saves.backup_saves(ctx.library, a.id, card_root)
    own_backups(ctx.library, card_root, a.id)
    (ad / "Save01.lsd").write_bytes(b"new")
    hand_copy(card_root, "Stranger", "Stranger", eboot_title="Stranger", saves_={"Save01.lsd": b"s"})
    ctx.set_card(card_from_path(card_root))
    plan = plan_two_way(ctx.library, card_root, Layout.PER_GAME)
    dlg = SyncDialog(ctx, plan, None)
    qtbot.addWidget(dlg)
    dlg.show()
    assert set(dlg.section_checks) == {Direction.TO_PSP, Direction.TO_PC}
    assert b.id in dlg.game_checks and dlg.game_checks[b.id].isChecked()       # copy Beta
    assert a.id not in dlg.game_checks                                         # Alpha up to date: no game checkbox
    assert a.id in dlg.save_checks and dlg.save_checks[a.id].isChecked()       # Alpha saves: PSP newer -> pull
    assert dlg.save_dir[a.id] == Direction.TO_PC
    stranger = [k for k in dlg.game_checks if k.startswith("card:")]
    assert len(stranger) == 1 and dlg.game_checks[stranger[0]].isChecked()
    # global save toggle: off then on
    assert dlg.all_saves.checkState() == Qt.CheckState.Checked
    dlg.all_saves.setCheckState(Qt.CheckState.Unchecked)
    dlg._all_saves_clicked()
    assert not dlg.save_checks[a.id].isChecked() and dlg.sel.saves[a.id] is None
    dlg.all_saves.setCheckState(Qt.CheckState.Checked)
    dlg._all_saves_clicked()
    assert dlg.sel.saves[a.id] == Direction.TO_PC
    # section tri-state: untick everything going to the PSP
    dlg.section_checks[Direction.TO_PSP].setCheckState(Qt.CheckState.Unchecked)
    dlg._section_clicked(Direction.TO_PSP)
    assert not dlg.game_checks[b.id].isChecked() and not dlg.sel.game_on(plan.get(b.id))
    assert dlg.section_checks[Direction.TO_PSP].checkState() == Qt.CheckState.Unchecked
    assert dlg.start_btn.isEnabled()      # the PSP -> PC side is still ticked
    # flip the clash: Alpha saves now go PC -> PSP (section rebuilt)
    dlg._flip(a.id, Direction.TO_PSP)
    assert dlg.save_dir[a.id] == Direction.TO_PSP and dlg.sel.saves[a.id] == Direction.TO_PSP
    assert "PC saves are newer" in dlg.save_note_text(a.id)
    assert dlg.section_checks[Direction.TO_PSP].checkState() == Qt.CheckState.PartiallyChecked
    # run it
    with qtbot.waitSignal(ctx.card_contents_changed, timeout=60000):
        dlg._start()
    assert dlg.result is not None and not dlg.result.failed, dlg.result and dlg.result.failed
    assert (ad / "Save01.lsd").read_bytes() == b"old"                          # PC backup pushed...
    first, second = saves.list_backups(ctx.library, a.id)[:2]                  # ...PSP backed up first, and it stays so
    assert first.restored and (first.path / "Save01.lsd").read_bytes() == b"old"
    assert (second.path / "Save01.lsd").read_bytes() == b"new"
    assert not (card_root / "PSP" / "GAME" / "BetaGame").exists()
    assert any(g.title == "Stranger" for g in ctx.library.games())


def test_psp_page_lists_hand_copies_and_refreshes_free_space_text(ctx, qtbot, tmp_path, monkeypatch):
    from pspurp.core import Card
    from pspurp.ui import psp_page
    from test_twoway import hand_copy
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    hand_copy(card_root, "YumeNikki", "x", eboot_title="Yume Nikki")
    c = card_from_path(card_root)
    monkeypatch.setattr(psp_page, "scan_drives", lambda: ([c], []))
    page = psp_page.PspPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: page.status is not None and page.poll_job is None, timeout=10000)
    page.timer.stop()
    assert [cg.title for cg in page.status.unmanaged] == ["Yume Nikki"]
    labels = [w.text() for w in page.list_host.findChildren(psp_page.QLabel)]
    assert any("Yume Nikki" in t for t in labels) and any("copied by hand" in t for t in labels)
    assert page.sync_btn.isEnabled()
    # free space changes without the set of cards changing: dropdown text follows the bar
    fake = Card(c.root, c.label, 80 << 20, c.total_bytes)
    page._cards_found([fake])
    assert "80.0 MB free" in page.combo.currentText()
    assert "80.0 MB free" in page.space.label.text()
    ctx.card = Card(c.root, c.label, int(4.7 * (1 << 20)), c.total_bytes)
    page.refresh_status()
    assert "4.7 MB free" in page.combo.currentText() and "4.7 MB free" in page.space.label.text()
    qtbot.waitUntil(lambda: page.status_job is None and page.poll_job is None, timeout=10000)


def test_manage_update_syncs_on_the_psp_page(ctx, qtbot, tmp_path):
    from types import SimpleNamespace
    from pspurp.ui.manage_dialog import ManageDialog
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    got = []
    dlg = ManageDialog(ctx, None, on_sync=got.append)
    qtbot.addWidget(dlg)
    dlg._update(SimpleNamespace(game_id="g1"))
    assert got == [["g1"]] and dlg.result() == dlg.DialogCode.Accepted
    qtbot.waitUntil(lambda: not dlg.list_job.isRunning(), timeout=30000)


def test_manage_dialog_lists_deletes_and_moves(ctx, qtbot, tmp_path):
    from pspurp.core import import_game, saves
    from pspurp.core.manage import list_card_games
    from pspurp.core.sync import plan_sync, run_sync
    from pspurp.ui.manage_dialog import DeleteConfirm, ManageDialog, _run_batch
    from test_twoway import game_src, hand_copy, homebrew
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    run_sync(plan_sync(ctx.library, card_root, Layout.PER_GAME, [a.id]))
    (card_root / "PSP" / "GAME" / "AlphaGame" / "Save01.lsd").write_bytes(b"a")
    sd = hand_copy(card_root, "Stranger", "Stranger", eboot_title="Stranger", saves_={"Save01.lsd": b"s"})
    homebrew(card_root, "Emu")
    ctx.set_card(card_from_path(card_root))
    dlg = ManageDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.waitUntil(lambda: bool(dlg.entries), timeout=30000)
    assert [e.title for e in dlg.entries] == ["Alpha Game", "Stranger"]
    assert not dlg.delete_btn.isEnabled()
    dlg.all_cb.setChecked(True)
    dlg._select_all()
    assert dlg.delete_btn.isEnabled() and "(2)" in dlg.delete_btn.text()
    # confirmation: a game not in the library gets "Move to PC, then delete" as the primary action
    confirm_dlg = DeleteConfirm(dlg.selected(), None)
    qtbot.addWidget(confirm_dlg)
    texts = [b.text() for b in confirm_dlg.findChildren(type(dlg.delete_btn))]
    assert "Move to PC, then delete" in texts and "Delete anyway" in texts
    # owner 12-13: "Also delete saves" off by default, so the saves stay on the memory stick
    assert confirm_dlg.backup.isChecked() and not confirm_dlg.delete_saves.isChecked() and confirm_dlg.keep
    assert confirm_dlg.delete_saves.text() == "Also delete saves (2 save files)"
    # review run51 #5: "Back up saves" is only a choice when the saves go: greyed (still ticked) while they stay
    assert not confirm_dlg.backup.isEnabled() and confirm_dlg.backup_first and confirm_dlg.backup.toolTip()
    confirm_dlg.delete_saves.setChecked(True)
    assert not confirm_dlg.keep and confirm_dlg.backup.isEnabled() and confirm_dlg.backup_first
    confirm_dlg.backup.setChecked(False)
    assert not confirm_dlg.backup_first
    confirm_dlg.delete_saves.setChecked(False)          # kept saves: a copy goes to the PC anyway
    assert not confirm_dlg.backup.isEnabled() and confirm_dlg.backup.isChecked() and confirm_dlg.backup_first
    confirm_dlg.delete_saves.setChecked(True)           # his "no backup" pick comes back
    assert confirm_dlg.backup.isEnabled() and not confirm_dlg.backup_first
    # the batch with the box off: only the game files go, the save stays in the folder
    kept, failed, _stopped = _run_batch(dlg.selected()[:1], card_root, ctx.library, "delete", True, True)
    assert not failed and kept[0].saves_kept
    assert sorted(p.name for p in (card_root / "PSP" / "GAME" / "AlphaGame").iterdir()) == ["Save01.lsd", "pspurp.json"]
    import shutil
    shutil.rmtree(card_root / "PSP" / "GAME" / "AlphaGame")
    run_sync(plan_sync(ctx.library, card_root, Layout.PER_GAME, [a.id]))
    (card_root / "PSP" / "GAME" / "AlphaGame" / "Save01.lsd").write_bytes(b"a")
    # the batch the dialog runs with the box ticked: Alpha deleted with its save backed up, Stranger moved first
    done, failed, stopped = _run_batch(dlg.selected(), card_root, ctx.library, "move", True, False)
    assert not failed and not stopped and len(done) == 2
    assert not (card_root / "PSP" / "GAME" / "AlphaGame").exists() and not sd.exists()
    assert (card_root / "PSP" / "GAME" / "Emu").exists()
    assert saves.list_backups(ctx.library, a.id)[0].files == ["Save01.lsd"]
    assert [r.title for r in ctx.library.games()] == ["Alpha Game", "Stranger"]
    with qtbot.waitSignal(ctx.library_changed, timeout=5000):
        dlg._finished((done, failed, stopped))
    assert dlg.stack.currentIndex() == 2 and "freed" in dlg.banner.headline.text()
    assert list_card_games(ctx.library, card_root, Layout.PER_GAME) == []
    # the stick goes: no old rows, ticks or an enabled "Delete selected" stay behind
    dlg.reload()
    qtbot.waitUntil(lambda: dlg.list_job.isFinished(), timeout=10000)
    ctx.set_card(None)
    dlg.reload()
    assert dlg.entries == [] and not dlg.checks and not dlg.delete_btn.isEnabled()
    assert dlg.note.text() == "No memory stick is connected."
    assert dlg.empty is None                     # no stick: the note says so, no "No games on this stick" page


def test_manage_dialog_with_no_games_shows_an_empty_state(ctx, qtbot, tmp_path):
    """B-L7: a stick with no games: the Library's empty look ("No games on this memory stick" + what fills it),
    not a muted line over blank space."""
    from pspurp.ui.manage_dialog import ManageDialog
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    dlg = ManageDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.waitUntil(lambda: dlg.list_job.isFinished() and dlg.empty is not None, timeout=10000)
    from PySide6.QtWidgets import QLabel
    texts = [w.text().replace("\u200b", "") for w in dlg.empty.findChildren(QLabel)]
    assert "No games on this memory stick" in texts and "Sync puts your library's games here." in texts
    qtbot.waitUntil(dlg.empty.isVisible, timeout=3000)   # a widget added to a shown layout is shown one event later
    assert dlg.entries == [] and not dlg.delete_btn.isEnabled()


def test_manage_batch_stop_touches_no_further_game(ctx, qtbot, tmp_path):
    """Stop during a multi-game delete: the games not reached stay on the stick, and the page says "Stopped",
    not "N done, 1 failed"."""
    from pspurp.core import import_game
    from pspurp.core.jobs import CancelToken
    from pspurp.core.manage import list_card_games
    from pspurp.core.sync import plan_sync, run_sync
    from pspurp.ui import manage_dialog
    from pspurp.ui.manage_dialog import DeleteConfirm, ManageDialog, _entry_detail, _run_batch
    from test_twoway import game_src
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    run_sync(plan_sync(ctx.library, card_root, Layout.PER_GAME, [a.id, b.id]))
    entries = list_card_games(ctx.library, card_root, Layout.PER_GAME)
    assert len(entries) == 2
    # the chip says "In your library"; the muted line doesn't repeat it
    assert "In your library" not in _entry_detail(entries[0]) and "Only on the PSP" not in _entry_detail(entries[0])
    token = CancelToken()
    real = manage_dialog.delete_card_game

    def delete_then_stop(*a_, **kw):
        out = real(*a_, **kw)
        token.cancel()                   # Stop pressed while the first game was being deleted
        return out
    manage_dialog.delete_card_game = delete_then_stop
    try:
        done, failed, stopped = _run_batch(entries, card_root, ctx.library, "delete", False, False, cancel=token)
    finally:
        manage_dialog.delete_card_game = real
    assert stopped and len(done) == 1 and not failed
    assert len(list_card_games(ctx.library, card_root, Layout.PER_GAME)) == 1
    dlg = ManageDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg._finished((done, failed, stopped))
    assert dlg.done_title.text() == "Stopped"
    assert dlg.banner.headline.text() == "1 game done before you stopped; the rest are still on the memory stick"
    dlg._finished(([], {}, True))         # the job's own cancelled signal (Add to library stopped)
    assert dlg.done_title.text() == "Stopped" and "failed" not in dlg.banner.headline.text()
    # a big selection: the confirm lists 8 lines and "…and N more", never 40 rows taller than the screen
    many = entries * 20
    confirm_dlg = DeleteConfirm(many, None)
    qtbot.addWidget(confirm_dlg)
    from PySide6.QtWidgets import QLabel
    assert any("…and 32 more" in lbl.text() for lbl in confirm_dlg.findChildren(QLabel))
    assert confirm_dlg.windowTitle() == "Delete from the memory stick?"


def test_sync_dialog_only_keys_and_space_help(ctx, qtbot, tmp_path):
    from pspurp.core import import_game
    from pspurp.core.sync import SPACE_MARGIN
    from test_twoway import game_src
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    plan = plan_two_way(ctx.library, card_root, Layout.PER_GAME)
    dlg = SyncDialog(ctx, plan, None, only_keys={a.id})
    qtbot.addWidget(dlg)
    dlg.show()
    assert dlg.game_checks[a.id].isChecked() and not dlg.game_checks[b.id].isChecked()
    assert not dlg.warn_box.isVisible() and dlg.start_btn.isEnabled()
    # room for one game only: the help names the game to untick and the link offers the Manage view
    dlg.game_checks[b.id].setChecked(True)
    plan.free_bytes = plan.get(a.id).game_bytes + SPACE_MARGIN
    dlg._refresh_headers()
    assert dlg.warn_box.isVisible() and not dlg.start_btn.isEnabled()
    assert "Unticking “" in dlg.warn.text() and dlg.untick_btn.isVisible()
    assert dlg.warn.objectName() == "Warn"           # the theme's warn colour, not the selection colour
    dlg._apply_unticks()
    assert dlg.start_btn.isEnabled() and not dlg.warn_box.isVisible()
    assert sum(1 for cb in dlg.game_checks.values() if cb.isChecked()) == 1
    dlg._open_manage()
    assert dlg.wants_manage
    # a sync that fails partway may have written some files: no "Nothing was changed" promise
    dlg._failed("The PSP stopped answering", "")
    assert "needs update" in dlg.eject_text.text() and "Nothing was changed" not in dlg.eject_text.text()


def test_sync_dialog_lists_a_refused_build_without_a_tick(ctx, qtbot, tmp_path):
    """A build the PSP's player refuses (SyncItem.refused): its reason shows and nothing can tick it, also for a
    "Keep on PC only" game."""
    from pspurp.core import import_game
    from test_twoway import game_src
    from PySide6.QtWidgets import QCheckBox, QLabel
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), ctx.library)
    c = import_game(game_src(tmp_path / "s" / "Gamma", "Gamma Game"), ctx.library)
    ctx.library.set_psp_sync(b.id, False)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    plan = plan_two_way(ctx.library, card_root, Layout.PER_GAME)
    plan.get(a.id).refused = plan.get(b.id).refused = "it won't start."
    dlg = SyncDialog(ctx, plan, None)
    qtbot.addWidget(dlg)
    dlg.show()
    assert set(dlg.game_checks) == {c.id} and dlg.game_checks[c.id].isChecked()
    assert sum("Not copied: it won't start." in w.text() for w in dlg.findChildren(QLabel)) == 2
    for w in dlg.findChildren(QLabel):
        if type(w).__name__ == "ClickLabel":
            qtbot.mouseClick(w, Qt.MouseButton.LeftButton)
    assert not any(w.isChecked() for w in dlg.findChildren(QCheckBox) if not w.isEnabled())
    assert not dlg.sel.game_on(plan.get(a.id)) and not dlg.sel.game_on(plan.get(b.id))


@pytest.mark.parametrize("dark", [False, True])
def test_pick_upload_dialog_rows_fit_and_follow_the_system(ctx, qtbot, qapp, dark):
    from pspurp.core import itch
    from pspurp.ui.discover_page import PickUploadDialog
    from test_itch import INTO_RUINS, SOULSTICE
    theme.apply(qapp, dark=dark)
    for raw, sysid, first in ((SOULSTICE, "love", "soulstice.love"), (INTO_RUINS, "pico8", "intoruins_offline_carts.zip")):
        ups = itch.pick_uploads([itch.parse_upload(d) for d in raw], sysid)
        dlg = PickUploadDialog(ups, "Game", None, system=sysid)
        qtbot.addWidget(dlg)
        dlg.resize(dlg.minimumSize())
        dlg.show()
        qtbot.waitExposed(dlg)
        geo = [r.geometry() for r in dlg.rows]
        assert all(a.bottom() < b.top() for a, b in zip(geo, geo[1:]))          # rows never overlap
        for r in dlg.rows:
            assert r.meta.height() >= r.meta.fontMetrics().height() - 1         # the text line fits its row
        assert dlg.rows[0].upload.filename == first and dlg.rows[0].reason is not None and dlg.rows[1].reason is None
        assert itch.pick_hint(sysid) in dlg.hint.text()
        dlg.rows[1].clicked.emit(dlg.rows[1].upload)
        dlg.accept()
        assert dlg.choice is ups[1]
    theme.apply(qapp, dark=False)


def _endless_feed(match_every: int = 0):
    """A list that never ends: every page is 36 new games; with ``match_every`` every n-th one is a 'needle'."""
    def route(url, _params, _data):
        n = int(url.split("page=")[1]) if "page=" in url else 1
        items = []
        for i in range(36):
            k = (n - 1) * 36 + i
            title = f"Needle {k}" if match_every and k % match_every == 0 else f"Game {k}"
            items.append(f"<item><title>{title}</title><plainTitle>{title}</plainTitle>"
                         f"<link>https://dev{k}.itch.io/g{k}</link><price>$0.00</price></item>")
        return (200, ("<rss><channel>" + "".join(items) + "</channel></rss>").encode())
    return route


def _feed_calls(http, src):
    base = src.url(1, True)
    return [c for c in http.calls if c[1].split("?")[0] == base]


def test_discover_search_without_match_stops_at_the_cap(ctx, qtbot):
    from test_itch import FakeHttp
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    pico = next(s for s in itch.SOURCES if s.key == "pico8")
    http = FakeHttp({("GET", pico.url(1, True)): _endless_feed()})
    ctx.itch_http = http
    ctx.settings.extra["discover_engines"] = ["pico8"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.prefetch_limit = 0
    page.resize(1000, 650)
    page.show()
    page.select_source("pico8")
    qtbot.waitUntil(lambda: page.model.rowCount() >= 36, timeout=10000)
    page.search.setText("willio")
    cap = page.SEARCH_UP_TO
    qtbot.waitUntil(lambda: page.stack.currentWidget() is page.no_results, timeout=20000)
    qtbot.wait(800)   # nothing more is fetched once it stopped
    st = page._state()
    pages = -(-cap // 36)
    assert len(_feed_calls(http, pico)) == pages and len(st.games) == cap == page.model.rowCount()
    assert page.status.text() == f"0 of {cap} games match" and not page.more_indicator.isVisible()
    assert f"Stopped after {cap} games" in page.search_status_label.text()
    assert page.search_further_btn.isVisible() and page.no_results_further.isVisible()
    # the empty state can't page by "scrolling" either
    page._scrolled()
    page._maybe_load_more(from_scroll=True)
    qtbot.wait(300)
    assert len(_feed_calls(http, pico)) == pages
    # not signed in: the hint to sign in for a broader search, no API call
    assert page.api_box.isVisible() and page.api_sign_in.isVisible()
    assert not [c for c in http.calls if "/search/games" in c[1]]
    # "Search further" checks another cap's worth, then stops again
    page.search_further_btn.click()
    qtbot.waitUntil(lambda: len(page._state().games) == 2 * cap, timeout=20000)
    qtbot.wait(800)
    assert len(_feed_calls(http, pico)) == -(-2 * cap // 36)
    assert f"Stopped after {2 * cap} games" in page.search_status_label.text()
    # clearing the search shows the games held back past the cap
    page.search.setText("")
    assert page.model.rowCount() == len(page._state().games) > 2 * cap and not page._state().held


def test_discover_search_with_few_matches_stops_and_cancels(ctx, qtbot):
    from test_itch import FakeHttp
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    pico = next(s for s in itch.SOURCES if s.key == "pico8")
    bitsy = next(s for s in itch.SOURCES if s.key == "bitsy")
    http = FakeHttp({("GET", pico.url(1, True)): _endless_feed(match_every=50),
                     ("GET", bitsy.url(1, True)): _endless_feed()})
    ctx.itch_http = http
    ctx.settings.extra["discover_engines"] = ["pico8"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.prefetch_limit = 0
    page.resize(1000, 650)
    page.show()
    page.select_source("pico8")
    qtbot.waitUntil(lambda: page.model.rowCount() >= 36, timeout=10000)
    page.search.setText("needle")
    cap = page.SEARCH_UP_TO
    qtbot.waitUntil(lambda: page.search_further_btn.isVisible(), timeout=20000)
    qtbot.wait(800)
    assert len(page._state().games) == cap and page.proxy.rowCount() == cap // 50
    assert len(_feed_calls(http, pico)) == -(-cap // 36)
    assert page.stack.currentWidget() is page.view
    assert page.search_status_label.text().startswith(f"Stopped after {cap} games: {cap // 50} results")
    # another list with no match starts paging; switching tabs (hiding the page) stops it at once
    page.select_source("bitsy")
    qtbot.waitUntil(lambda: len(_feed_calls(http, bitsy)) >= 2, timeout=10000)
    qtbot.waitUntil(lambda: not page.busy(), timeout=10000)
    page.hide()
    n = len(_feed_calls(http, bitsy))
    qtbot.wait(800)
    assert len(_feed_calls(http, bitsy)) == n < -(-cap // 36)
    # back on the tab: the search carries on; clearing it stops the search paging
    page.show()
    qtbot.waitUntil(lambda: len(_feed_calls(http, bitsy)) > n, timeout=10000)
    page.search.setText("")
    qtbot.waitUntil(lambda: not page.busy(), timeout=10000)
    n = len(_feed_calls(http, bitsy))
    qtbot.wait(800)
    assert len(_feed_calls(http, bitsy)) == n   # the list fills the view: no more background pages


def test_discover_itch_search_group_when_signed_in(ctx, qtbot):
    from test_itch import FakeHttp
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    api = itch.API_BASE
    http = _feed_http()
    http.routes[("GET", api + "/profile")] = (200, {"user": {"id": 1, "username": "lead"}})
    http.routes[("GET", api + "/search/games")] = (200, {"games": [
        {"id": 1, "url": "https://a.itch.io/dank-tomb", "title": "Dank Tomb", "min_price": 0},
        {"id": 3, "url": "https://c.itch.io/shooter", "title": "Shooter", "min_price": 0},
    ], "per_page": 50, "page": 1})
    http.routes[("GET", "https://a.itch.io/dank-tomb/data.json")] = (200, {"id": 1, "tags": ["pico-8"]})
    http.routes[("GET", "https://c.itch.io/shooter/data.json")] = (200, {"id": 3, "tags": ["fps"]})
    http.routes[("GET", api + "/games/3/uploads")] = (200, {"uploads": [{"id": 8, "filename": "s.zip"}]})
    ctx.itch_http = http
    ctx.itch_token = "TOK"
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.API_SEARCH_DELAY_MS = 0
    page.show()
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    page.search.setText("dank tomb")
    qtbot.waitUntil(lambda: page.api_model.rowCount() == 1, timeout=10000)
    assert page.api_box.isVisible() and page.api_view.isVisible() and not page.api_sign_in.isVisible()
    assert page.api_model.games[0].title == "Dank Tomb"
    assert "1 other result isn't a game" in page.api_status.text()
    page.api_show_hidden.click()
    assert [g.title for g in page.api_model.games] == ["Dank Tomb", "Shooter"]
    assert page.api_model.dimmed.get("https://c.itch.io/shooter")
    page.api_view.setCurrentIndex(page.api_model.index(0, 0))
    assert page.details.isVisible() and page.details.title.text() == "Dank Tomb"
    # clearing the search hides the group; the result is kept for the same query
    page.search.setText("")
    assert not page.api_box.isVisible()
    n = len([c for c in http.calls if "/search/games" in c[1]])
    page.search.setText("dank tomb")
    qtbot.wait(200)
    assert len([c for c in http.calls if "/search/games" in c[1]]) == n and page.api_model.rowCount() == 2


def _engine_feed(prefix: str, sizes: dict, shared: str = ""):
    """FakeHttp route: page N holds ``sizes[N]`` games named <prefix><i> (plus a ``shared`` game on page 1)."""
    def route(url, _params, _data):
        n = int(url.split("page=")[1]) if "page=" in url else 1
        start = sum(v for k, v in sizes.items() if k < n)
        items = [f"{prefix}{start + i}" for i in range(sizes.get(n, 0))]
        if shared and n == 1:
            items[1] = shared
        body = "".join(f"<item><title>{t}</title><plainTitle>{t}</plainTitle><link>https://dev.itch.io/{t}</link>"
                       f"<price>$0.00</price></item>" for t in items)
        return (200, f"<rss><channel>{body}</channel></rss>".encode())
    return route


def test_discover_merges_selected_engines_and_pages_each(ctx, qtbot):
    from test_itch import FakeHttp
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    src = {k: itch.SOURCES_BY_KEY[k] for k in ("pico8", "bitsy", "gba")}
    http = FakeHttp({("GET", src["pico8"].url(1, True)): _engine_feed("p", {1: 36, 2: 36}, shared="both"),
                     ("GET", src["bitsy"].url(1, True)): _engine_feed("b", {1: 5}, shared="both"),
                     ("GET", src["gba"].url(1, True)): _engine_feed("g", {1: 36, 2: 4})})
    ctx.itch_http = http
    ctx.settings.extra["discover_engines"] = ["pico8", "bitsy", "gba"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.prefetch_limit = 0
    page.FETCH_DELAY_MS = 120
    page.resize(1000, 650)
    page.show()
    assert page.engines_btn.text() == f"Engines: 3 of {len(itch.SOURCES)}"
    qtbot.waitUntil(lambda: page.loading_text.text() == "Loading 2 of 3 lists…", timeout=5000)
    qtbot.waitUntil(lambda: page.model.rowCount() == 36 + 5 + 36 - 1, timeout=10000)
    calls = lambda s: [c for c in http.calls if c[1].split("?")[0] == s.url(1, True)]  # noqa: E731
    assert [len(calls(s)) for s in src.values()] == [1, 1, 1]
    titles = [x.title for x in page.model.games]
    assert titles[:3] == ["g0", "p0", "b0"]   # each engine's top game first, in turns (list order)
    both = next(x for x in page.model.games if x.title == "both")
    assert both.engines == ["pico8", "bitsy"] and titles.count("both") == 1
    # scrolling fetches the next page of the full feeds only (bitsy ended); the batch is appended
    sb = page.view.verticalScrollBar()
    qtbot.waitUntil(lambda: sb.maximum() > 0, timeout=5000)
    sb.setValue(sb.maximum())
    qtbot.waitUntil(lambda: page.model.rowCount() == 76 + 36 + 4, timeout=10000)
    assert [len(calls(s)) for s in src.values()] == [2, 1, 2]
    assert [x.title for x in page.model.games][:76] == titles    # nothing already shown moved
    sb.setValue(sb.maximum())
    qtbot.waitUntil(lambda: page.status.text() == "All 116 games", timeout=10000)
    assert [len(calls(s)) for s in src.values()] == [3, 1, 2]    # gba's short page 2 ended it
    # a search counts every engine's games
    page.search.setText("b4")
    assert page.proxy.rowCount() == 1 and "3 engines" in page.search_status_label.text()
    page.search.setText("")
    # switching the order re-sorts locally from the cached pages: no new requests
    n = len(http.calls)
    page.sort_box.setCurrentIndex(page.sort_box.findData("title"))
    qtbot.waitUntil(lambda: page.model.rowCount() >= 76, timeout=5000)
    assert len(http.calls) == n and page.model.games[0].title == "b0"


def test_discover_engine_selection_is_remembered(ctx, qtbot):
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    # first run: every engine but RPG Maker (version unknown); Ren'Py (on by default) is selected too
    assert page.engine_keys == itch.DEFAULT_SOURCES + ("renpy",)
    assert "rpgmaker" not in page.engine_keys
    assert page.engines_btn.text() == f"Engines: {len(itch.SOURCES) - 1} of {len(itch.SOURCES)}"
    assert page.engine_picker.selected() == list(itch.DEFAULT_SOURCES) + ["renpy"]
    page.show()
    page.engine_picker.none_btn.click()
    page._engines_menu_closed()                                           # closing the menu applies at once
    assert page.engine_keys == () and page.stack.currentWidget() is page.no_engine
    assert ctx.settings.extra["discover_engines"] == []
    page.engine_picker.boxes["bitsy"].setChecked(True)
    page.engine_picker.boxes["pico8"].setChecked(True)
    qtbot.waitUntil(lambda: page.engine_keys == ("pico8", "bitsy"), timeout=3000)
    assert ctx.settings.extra["discover_engines"] == ["pico8", "bitsy"]
    again = DiscoverPage(ctx)
    qtbot.addWidget(again)
    assert again.engine_keys == ("pico8", "bitsy") and again.engines_btn.text() == f"Engines: 2 of {len(itch.SOURCES)}"
    assert again.engine_picker.selected() == ["pico8", "bitsy"]
    again.show()
    again.no_engine.button.click() if again.stack.currentWidget() is again.no_engine else None
    again.engine_picker.all_btn.click()
    again._engines_menu_closed()
    assert len(again.engine_keys) == len(itch.SOURCES)


def test_discover_serves_newest_and_search_from_the_game_index(ctx, qtbot, monkeypatch):
    from test_game_index import URL, Server, row, tsv
    import gzip
    from pspurp.ui.discover_page import ROLE_GAME, DiscoverPage
    monkeypatch.setenv("PSPURP_INDEX", URL)
    srv = Server()
    srv.put("easyrpg", gzip.compress(tsv(*(row(i, "easyrpg", f"Game {i}", created=i) for i in range(1, 41)),
                                         row(99, "easyrpg", "Café Nocturne", created=0, text="dream"))), '"e1"')
    ctx.index_http = srv
    from pspurp.core import game_index
    game_index.default_index().sync(srv)                            # an earlier session downloaded it
    ctx.settings.extra["discover_engines"] = ["easyrpg", "gba"]
    ctx.settings.extra["discover_filters"] = {"sort": "newest"}
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: page.index.ready and page.model.rowCount() >= 36 and not page.busy(), timeout=10000)
    assert page.model.games[0].title == "Game 40" and page.model.games[0].engines == ["easyrpg"]
    qtbot.waitUntil(lambda: not page.busy(), timeout=10000)
    itch_urls = [c[1] for c in ctx.itch_http.calls]
    assert not any("easyrpg" in u for u in itch_urls if "/games/newest/" not in u)   # served by the index …
    assert any("tag-gba" in u for u in itch_urls)                   # … GBA isn't in it: itch's feed
    assert page.index_note.text().startswith("Index: 41 games")
    page.search.setText("cafe dream")                               # every match at once, accents ignored
    assert page.proxy.rowCount() == 1 and page.proxy.index(0, 0).data(ROLE_GAME).title == "Café Nocturne"
    assert page.stack.currentWidget() is page.view
    assert page.search_status_label.text().startswith("Showing 1 result for “cafe dream”")
    page.search.setText("")
    assert page.proxy.rowCount() == page.model.rowCount() >= 36
    page.sort_box.setCurrentIndex(page.sort_box.findData(""))      # Popular: the index's rank, no itch request
    qtbot.waitUntil(lambda: page.model.rowCount() >= 36 and not page.busy(), timeout=10000)
    listed = [c[1] for c in ctx.itch_http.calls if "/games/newest/" not in c[1]]   # (the hourly catch-up aside)
    assert not any("easyrpg" in u for u in listed)
    page.sort_box.setCurrentIndex(page.sort_box.findData("top-rated"))   # itch's own order → its feed
    qtbot.waitUntil(lambda: any("top-rated" in c[1] and "made-with-easyrpg" in c[1] for c in ctx.itch_http.calls),
                    timeout=10000)


def test_discover_tags_filter_locally_from_the_index_and_details_warn(ctx, qtbot, monkeypatch):
    from test_game_index import HEAD, HEAD2, URL, Server, row2, tsv
    import gzip
    from pspurp.core import game_index
    from pspurp.ui.discover_page import DiscoverPage
    monkeypatch.setenv("PSPURP_INDEX", URL)
    srv = Server()
    srv.version = 2
    body = tsv(row2(1, "adventure-game-studio", "Winter", "horror,short", created=3, odd="tags:unity"),
               row2(2, "adventure-game-studio", "Summer", "cute,short", created=2),
               row2(3, "adventure-game-studio", "Night", "horror", created=1)).replace(HEAD.encode(), HEAD2.encode())
    srv.put("adventure-game-studio", gzip.compress(body), '"a1"')
    ctx.index_http = srv
    game_index.default_index().sync(srv)
    ctx.settings.extra["discover_engines"] = ["ags"]
    ctx.settings.extra["discover_filters"] = {"sort": "newest", "tags": ["horror", "short"]}
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: page.index.ready and page.model.rowCount() == 1 and not page.busy(), timeout=10000)
    assert page.model.games[0].title == "Winter"                                   # tags filtered here, AND
    assert all("/games/newest/made-with-adventure-game-studio.xml" in c[1] for c in ctx.itch_http.calls)
    assert page.more_tags.isVisible()
    page.tag_chips["short"].setChecked(False)                                      # horror only
    qtbot.waitUntil(lambda: page.model.rowCount() == 2, timeout=5000)
    page._fill_tag_picker()
    picked = {page.tag_picker.list.item(i).data(Qt.ItemDataRole.UserRole): page.tag_picker.list.item(i).checkState()
              for i in range(page.tag_picker.list.count())}
    assert picked["horror"] == Qt.CheckState.Checked and picked["short"] == Qt.CheckState.Unchecked
    page.search.setText("cute")                                                    # the search reads tags too
    assert page.proxy.rowCount() == 0                                              # (Summer isn't "horror")
    page.tag_chips["horror"].setChecked(False)
    qtbot.waitUntil(lambda: page.proxy.rowCount() == 1, timeout=5000)
    assert page.proxy.index(0, 0).data(Qt.ItemDataRole.DisplayRole) == "Summer"
    page.search.setText("")
    qtbot.waitUntil(lambda: page.proxy.rowCount() == 3, timeout=5000)
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert page.details.odd_note.isVisible()
    assert page.details.odd_note.text() == "itch lists this as made with AGS, but its tags say Unity."
    assert page.details.tags_box.isVisibleTo(page.details) and len(page.details.tag_chips) == 2


def test_discover_tags_never_ask_itch(ctx, qtbot, monkeypatch):
    """Picking tags filters the index copy (even an engine still filling); engines without one show nothing and
    a note. No itch list is fetched for tags, whatever the order."""
    from test_game_index import HEAD, HEAD2, URL, Server, row2, tsv
    import gzip
    from pspurp.core import game_index
    from pspurp.ui.discover_page import DiscoverPage
    monkeypatch.setenv("PSPURP_INDEX", URL)
    srv = Server()
    srv.version = 2
    srv.complete["easyrpg"] = False
    body = tsv(row2(1, "easyrpg", "Fog", "horror,short", created=3), row2(2, "easyrpg", "Sun", "cute", created=2),
               row2(3, "easyrpg", "Bare", "", created=1)).replace(HEAD.encode(), HEAD2.encode())
    srv.put("easyrpg", gzip.compress(body), '"e1"')
    ctx.index_http = srv
    game_index.default_index().sync(srv)
    ctx.settings.extra["discover_engines"] = ["easyrpg", "gba", "pico8"]
    ctx.settings.extra["discover_filters"] = {"sort": "newest"}
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: page.index.ready and not page.busy() and page._index_job is None, timeout=10000)
    n = len(ctx.itch_http.calls)
    page._add_tag_chip("horror", checked=True)
    qtbot.waitUntil(lambda: page.model.rowCount() == 1 and not page.busy(), timeout=5000)
    assert page.model.games[0].title == "Fog"
    note = page.index_note.text()
    assert "Tags still loading for 1 game" in note and "Tags work once the index has GBA, PICO-8" in note
    page.sort_box.setCurrentIndex(page.sort_box.findData("top-rated"))        # an itch-only order: still local
    page._add_tag_chip("short", checked=True)
    page.tag_chips["horror"].setChecked(False)
    qtbot.waitUntil(lambda: not page.busy(), timeout=5000)
    assert [g.title for g in page.model.games] == ["Fog"]
    assert len(ctx.itch_http.calls) == n                                       # no request at all for tags


def test_discover_tags_without_any_index_ask_nothing(ctx, qtbot):
    from pspurp.ui.discover_page import DiscoverPage
    ctx.settings.extra["discover_engines"] = ["easyrpg", "bitsy"]
    ctx.settings.extra["discover_filters"] = {"sort": "newest", "tags": ["horror"]}
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: not page.busy() and page._index_job is None, timeout=10000)
    page._add_tag_chip("cute", checked=True)
    qtbot.waitUntil(lambda: not page.busy(), timeout=5000)
    assert ctx.itch_http.calls == [] and page.model.rowCount() == 0
    assert "Tags work once the index has EasyRPG, Bitsy" in page.index_note.text()


def _png(w=40, h=30, color="#3366cc") -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QColor, QImage
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(ba.data())


def test_discover_details_show_screenshots_tags_and_more_by_developer(ctx, qtbot):
    from PySide6.QtCore import Qt
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage, ROLE_GAME
    http = _feed_http()
    ctx.itch_http = http
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.details.INFO_DELAY_MS = 0
    page.resize(1000, 650)
    page.show()
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    g = page.proxy.index(0, 0).data(ROLE_GAME)
    dev = g.author
    shots = [f"https://img.itch.zone/s{i}/347x500/x.png" for i in range(3)]
    http.routes[("GET", g.url.rstrip("/") + "/data.json")] = (200, {
        "id": 1, "screenshots": shots, "tags": ["horror", "pixel-art"],
        "authors": [{"name": "Ako Dev", "url": f"https://{dev}.itch.io"}, {"name": "Composer", "url": "https://c.itch.io"}]})
    for u in shots:
        http.routes[("GET", u)] = (200, _png())
    other = f"https://{dev}.itch.io/other-game"
    http.routes[("GET", f"https://itch.io/games/by-{dev}.xml")] = (200, (
        f"<rss><channel><item><title>Other</title><plainTitle>Other</plainTitle><link>{other}</link>"
        f"<price>$0.00</price></item></channel></rss>").encode())
    http.routes[("GET", other + "/data.json")] = (200, {"id": 2, "tags": ["made-with-easyrpg", "rpg-maker-2003"]})
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    d = page.details
    assert [c.text() for c in d.engine_chips] == ["EasyRPG"] and d.dates.text().startswith("Released ")
    qtbot.waitUntil(lambda: len(d.thumbs) == 3, timeout=5000)
    assert [c.text() for c in d.tag_chips] == ["horror", "pixel art"]
    assert "Ako Dev" in d.author.text() and "Composer" in d.author.text() and "href" in d.author.text()
    qtbot.waitUntil(lambda: all(t.pm is not None for t in d.thumbs), timeout=5000)   # loaded lazily, cached on disk
    qtbot.waitUntil(lambda: len(d.more_cards) == 1, timeout=5000)
    assert d.more_box.isVisible() and d.more_cards[0].game.title == "Other"
    # a screenshot enlarges; the arrow keys step through them
    d.thumbs[1].click()
    v = d.viewer
    assert v is not None and v.isVisible() and v.counter.text() == "2 of 3"
    qtbot.keyClick(v, Qt.Key.Key_Right)
    assert v.counter.text() == "3 of 3" and not v.image.pixmap().isNull()
    qtbot.keyClick(v, Qt.Key.Key_Right)
    assert v.counter.text() == "1 of 3"
    qtbot.keyClick(v, Qt.Key.Key_Left)
    assert v.counter.text() == "3 of 3"
    assert not v.prev_btn.isHidden() and not v.next_btn.isHidden()
    v.close()
    from pspurp.ui.discover_widgets import ScreenshotViewer
    one = ScreenshotViewer(shots[:1], 0, lambda _u: None)         # one picture: no Previous / Next
    qtbot.addWidget(one)
    assert one.prev_btn.isHidden() and one.next_btn.isHidden() and one.counter.text() == "1 of 1"
    # a "More by" card opens in the panel, with engine chips judged from its tags
    d.more_cards[0].click()
    assert d.title.text() == "Other" and [c.text() for c in d.engine_chips] == ["EasyRPG", "RM2003"]
    # the list no longer shows the first game as picked, and clicking it brings it back
    assert not page.view.selectionModel().hasSelection() and not page.view.currentIndex().isValid()
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert d.title.text() == g.title


def _animated_gif(path, frames=3):
    from PIL import Image
    imgs = [Image.new("RGB", (60, 48), c) for c in ("red", "green", "blue")[:frames]]
    imgs[0].save(path, save_all=True, append_images=imgs[1:], duration=40, loop=0)
    return str(path)


def test_discover_gif_cover_animates_only_under_the_pointer(ctx, qtbot, tmp_path):
    pytest.importorskip("PIL")
    from PySide6.QtCore import QEvent
    from pspurp.core import itch
    from pspurp.ui.discover_page import DiscoverPage, ROLE_GAME
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.resize(1000, 650)
    games = [itch.ItchGame(url=f"https://d.itch.io/g{i}", title=f"G{i}", cover_url=f"https://img/g{i}.gif")
             for i in range(3)]
    page.show()
    qtbot.waitUntil(lambda: not page.busy(), timeout=5000)   # its own list (no network here) settles first
    page.model.set_games(games)
    page.stack.setCurrentWidget(page.view)
    assert page.proxy.index(0, 0).data(ROLE_GAME) is games[0]
    for i, g in enumerate(games):
        path = _animated_gif(tmp_path / f"g{i}.gif", frames=1 if i == 2 else 3)
        page.model._cover_loaded(g.cover_url, path)
    still = page.model.pixmaps[games[0].cover_url]
    assert not still.isNull() and not page.animator.playing        # a still (first frame) by default
    a = page.animator
    a._entered(page.proxy.index(0, 0))
    assert a.playing and a.url == games[0].cover_url
    # the next frame driven by hand, not by QMovie's timer (which could lag past any timeout on a loaded machine)
    assert a.movie is not None and a.movie.jumpToNextFrame() and a.movie.currentFrameNumber() > 0
    assert a.frame_for(games[0].cover_url) is not None and a.frame_for(games[1].cover_url) is None
    a._entered(page.proxy.index(1, 0))                              # one card at a time
    assert a.url == games[1].cover_url
    a._entered(page.proxy.index(2, 0))                              # a one-frame GIF doesn't animate
    assert a.movie is None
    a._entered(page.proxy.index(1, 0))
    a.eventFilter(page.view.viewport(), QEvent(QEvent.Type.Leave))  # the pointer leaves: it stops
    assert a.movie is None
    a._entered(page.proxy.index(1, 0))
    page.view.verticalScrollBar().valueChanged.emit(5)             # scrolling stops it too
    assert a.movie is None
    # cards are drawn from a scaled cover made once per size and pixel ratio
    from PySide6.QtCore import QSize
    p1 = page.model.scaled_cover(games[0].cover_url, QSize(182, 144), 2.0)
    assert p1.width() == 364 and p1.devicePixelRatio() == 2.0
    assert page.model.scaled_cover(games[0].cover_url, QSize(182, 144), 2.0) is p1


def test_space_bar_shows_what_a_sync_adds_and_frees(qtbot):
    from pspurp.ui.widgets import SpaceBar
    bar = SpaceBar()
    qtbot.addWidget(bar)
    bar.resize(500, 40)
    gb = 1024 ** 3
    bar.set_space(free=1 * gb, total=4 * gb, extra_needed=gb // 4, added=gb // 2, freed=gb // 4)
    assert bar.bar.used == 3 * gb and bar.bar.added == gb // 2 and bar.bar.freed == gb // 4
    assert "adds 512" in bar.label.text() and "frees 256" in bar.label.text() and "free afterwards" in bar.label.text()
    bar.grab()                                   # paints without errors
    bar.set_space(free=gb, total=4 * gb)         # plain card view: no sync legend
    assert "adds" not in bar.label.text() and bar.bar.added == 0


def test_sync_dialog_kept_on_pc_only_section(ctx, qtbot, tmp_path):
    from pspurp.core import Direction, import_game
    from pspurp.core.sync import plan_sync, run_sync
    from test_twoway import game_src
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    run_sync(plan_sync(ctx.library, card_root, Layout.PER_GAME, [a.id]))
    ctx.library.set_psp_sync(a.id, False)
    ctx.library.set_psp_sync(b.id, False)
    ctx.set_card(card_from_path(card_root))
    plan = plan_two_way(ctx.library, card_root, Layout.PER_GAME)
    dlg = SyncDialog(ctx, plan, None)
    qtbot.addWidget(dlg)
    dlg.show()
    assert {it.key for it in dlg.kept_items()} == {a.id, b.id}
    assert not dlg.kept_body.isVisible()                               # collapsed
    assert b.id not in [it.key for it in dlg._items_for(Direction.TO_PSP)]
    assert not dlg.game_checks[b.id].isChecked() and not dlg.start_btn.isEnabled()
    dlg.game_checks[b.id].setChecked(True)                             # one-off tick
    assert dlg.sel.game_on(plan.get(b.id)) and not ctx.library.get(b.id).psp_sync
    assert a.id in dlg.remove_checks
    dlg.remove_checks[a.id].setChecked(True)
    assert dlg.sel.remove_on(plan.get(a.id)) and dlg.start_btn.isEnabled()


def test_discover_adds_renpy_once_after_the_upgrade(ctx, qtbot):
    import json
    from pspurp.core import itch, paths
    from pspurp.core.settings import RENPY_UPGRADE, Settings
    from pspurp.ui.discover_page import DiscoverPage
    f = paths.settings_file()
    d = json.loads(f.read_text())
    d.pop("renpy_games")                                   # a settings file from before Ren'Py was a default engine
    d["extra"] = {"discover_engines": ["pico8"]}
    f.write_text(json.dumps(d))
    ctx.settings = Settings.load()
    assert ctx.settings.extra[RENPY_UPGRADE] is True and ctx.settings.renpy_games
    ctx.apply_experimental()
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    assert page.engine_keys == ("pico8", "renpy") and RENPY_UPGRADE not in ctx.settings.extra
    assert ctx.settings.extra["discover_engines"] == ["pico8", "renpy"]
    ctx.settings.extra["discover_engines"] = ["pico8"]     # unticked afterwards: stays unticked
    again = DiscoverPage(ctx)
    qtbot.addWidget(again)
    assert again.engine_keys == ("pico8",) and "renpy" in {s.key for s in itch.SOURCES}


def test_sync_dialog_starts_from_the_psp_page_ticks(ctx, qtbot, tmp_path, monkeypatch):
    """The card panel's Sync opens the dialog with the PSP page's ticks, so its totals match the page."""
    from pspurp.core import import_game
    from pspurp.core.twoway import Selection, selected_bytes
    from pspurp.ui import psp_page
    from test_twoway import game_src
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), ctx.library)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    plan = plan_two_way(ctx.library, card_root, Layout.PER_GAME)
    page_sel = Selection.proposed(plan)
    page_sel.games[b.id] = False                       # unticked on the page

    class Pending:
        def selection_for(self, p):
            return page_sel
    ctx._pending = Pending()
    seen = {}

    class Dlg:
        def __init__(self, c, p, parent, **kw):
            seen.update(kw)
            self.wants_manage = False

        def exec(self):
            return 0
    monkeypatch.setattr(psp_page, "SyncDialog", Dlg)
    from types import SimpleNamespace
    from unittest import mock
    page = SimpleNamespace(ctx=ctx, sync_btn=mock.Mock(), manage=lambda: None)   # no live page (its poll thread)
    page._page_selection = lambda p: psp_page.PspPage._page_selection(page, p)
    psp_page.PspPage._plan_ready(page, plan)
    assert seen.get("selection") is page_sel
    dlg = SyncDialog(ctx, plan, None, selection=page_sel)
    qtbot.addWidget(dlg)
    assert dlg.game_checks[a.id].isChecked() and not dlg.game_checks[b.id].isChecked()
    assert selected_bytes(dlg.plan, dlg.sel) == selected_bytes(plan, page_sel)
    assert dlg.battery_warning() == ""                 # no link hello: nothing known about the battery
    # the PSP's link hello says 12 % on battery power: the dialog warns, its Start stays usable
    from pspurp.core.link_state import Hello
    from PySide6.QtWidgets import QLabel
    ctx._pending = SimpleNamespace(connection=SimpleNamespace(hello=Hello(battery=12)),
                                   selection_for=lambda p: page_sel)
    dlg = SyncDialog(ctx, plan, None, selection=page_sel)
    qtbot.addWidget(dlg)
    assert "12%" in dlg.battery_warning() and dlg.start_btn.isEnabled()
    assert any("12%" in lb.text() for lb in dlg.findChildren(QLabel))


def test_theme_apply_only_restyles_on_a_change(qapp):
    """Re-applying the theme in use keeps the style and the style sheet (each re-polishes every widget); a switch
    still gives the other sheet and tells the widgets."""
    theme.apply(qapp, dark=False)
    style, sheet = qapp.style(), qapp.styleSheet()
    told = []

    def tell():
        told.append(1)
    theme.notifier.changed.connect(tell)
    try:
        theme.apply(qapp, dark=False)
        assert qapp.style() is style and qapp.styleSheet() == sheet and not told
        theme.apply(qapp, dark=True)
        assert qapp.styleSheet() == theme.stylesheet(theme.DARK) != sheet and len(told) == 1
        assert qapp.palette().window().color().name() != theme._palette(theme.LIGHT).window().color().name()
    finally:
        theme.notifier.changed.disconnect(tell)
        theme.apply(qapp, dark=False)
    assert qapp.styleSheet() == sheet


def test_closed_dialogs_are_freed(ctx, qtbot, tmp_path, monkeypatch):
    """Dialogs parented to the window are deleted once closed (each opened game page used to stay in memory,
    still getting the library's signals), and the caller can still read them right after exec()."""
    import shiboken6
    from pspurp.core import import_game
    rec = import_game(make_game(tmp_path / "src", "Leak Quest"), ctx.library)
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    opened = []

    def fake_exec(self):
        opened.append(self)
        return 0
    monkeypatch.setattr(GameDetailDialog, "exec", fake_exec)
    for _ in range(3):
        win.open_game(rec.id)
    assert len(opened) == 3 and shiboken6.isValid(opened[-1])   # deleted later, not under the caller
    qtbot.waitUntil(lambda: not any(shiboken6.isValid(d) for d in opened), timeout=5000)
    assert not win.findChildren(GameDetailDialog)
    ctx.library_changed.emit()                                 # no closed page answers any more


def test_closed_dialog_waits_for_its_running_job(qtbot):
    """A dialog closed while its job runs is freed only after the job's answer reached it (e.g. clearing a
    game's busy flag); a dialog without a running job goes at once."""
    import threading
    import shiboken6
    from PySide6.QtWidgets import QDialog
    from pspurp.ui.jobs import Job
    from pspurp.ui.widgets import run_modal
    gate, got = threading.Event(), []

    class Dlg(QDialog):
        def __init__(self):
            super().__init__()
            self.job = Job(lambda progress=None, cancel=None: gate.wait(10) and "done", with_progress=False)
            self.job.finished_ok.connect(self.answered)
            self.job.start()
            self.more = {"x": Job(lambda: gate.wait(10) and "more", with_progress=False)}   # held in a dict
            self.more["x"].finished_ok.connect(self.answered)
            self.more["x"].start()

        def answered(self, r):
            got.append(r)

        def exec(self):
            return 7
    d = Dlg()
    assert run_modal(d) == 7
    qtbot.wait(100)
    assert shiboken6.isValid(d) and not got                  # its job still runs: kept
    gate.set()
    qtbot.waitUntil(lambda: not shiboken6.isValid(d), timeout=5000)
    assert sorted(got) == ["done", "more"]

    class Plain(QDialog):
        def exec(self):
            return 1
    p = Plain()
    assert run_modal(p) == 1
    qtbot.waitUntil(lambda: not shiboken6.isValid(p), timeout=5000)
    assert run_modal(type("Stub", (), {"exec": lambda self: 3})()) == 3   # stand-ins (tests) are left alone


def test_pages_on_app_signals_are_freed(ctx, qtbot):
    """Widgets listening to the app's signals (ctx) use bound slots: once deleted they are gone, and a later
    signal reaches nothing (a lambda kept the Python side alive and called into the deleted widget)."""
    import gc
    import weakref
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent
    from pspurp.ui.saves_page import SavesPage
    from pspurp.ui.settings_page import SettingsPage
    from pspurp.ui.storage_ui import StorageCard
    from pspurp.ui.wifi_row import WifiLinkRow
    refs = []
    for cls in (WifiLinkRow, StorageCard, SavesPage, SettingsPage):
        w = cls(ctx)
        refs.append((cls.__name__, weakref.ref(w)))
        w.deleteLater()
        del w
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()
    alive = [n for n, r in refs if r() is not None and shiboken6.isValid(r())]
    assert not alive
    ctx.card_changed.emit(None)          # nobody left to answer: no "already deleted" error
    ctx.card_contents_changed.emit()
    ctx.library_changed.emit()
    ctx.settings_changed.emit()


def test_guarded_slot_splits_app_state_from_widgets(qapp):
    """jobs.guarded: ``fn`` while the owner exists, ``gone`` (the app's part, e.g. a busy flag) once it was
    deleted; a bound slot would lose the app's part, a bare lambda would call into the deleted widget."""
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QLabel
    from pspurp.ui.jobs import alive, guarded
    calls = []
    w = QLabel()
    ui = guarded(w, lambda m, d: (w.setText(m), calls.append(("ui", m, d))),
                 gone=lambda m, d: calls.append(("gone", m)))
    quiet = guarded(w, lambda: w.setText("x"))
    ui("a", "b")
    assert calls == [("ui", "a", "b")] and w.text() == "a" and alive(w)
    w.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(w) and not alive(w) and not alive(None)
    ui("c", "d")                       # no "already deleted" error: the app's part only
    assert quiet() is None             # no gone: nothing
    assert calls == [("ui", "a", "b"), ("gone", "c")]


def test_messages_for_a_closed_widget_have_no_parent(qapp, monkeypatch):
    """A job's error/info/confirm for a page or dialog that was deleted meanwhile shows without a parent."""
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QMessageBox, QWidget
    from pspurp.ui import widgets
    parents = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: parents.append(self.parent()) or 0)
    live, dead = QWidget(), QWidget()
    dead.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    widgets.show_error(dead, "m", "d")
    widgets.show_info(dead, "t", "m")
    assert widgets.confirm(dead, "t", "m") is False
    widgets.show_info(live, "t", "m")
    assert parents == [None, None, None, live]


def test_manage_update_writes_psp_names_on_the_stick(ctx, qtbot, tmp_path, monkeypatch):
    # #94: Manage → Update plans on the stick's shadow; the dialog's run replays through MountedCardFS
    from types import SimpleNamespace
    from pspurp.core import Selection, import_game, names, sync_core
    from pspurp.ui import manage_dialog, sync_dialog
    from test_twoway import game_src
    src = game_src(tmp_path / "s" / "Kana", "Kana Game")
    (src / "Sound" / "café.wav").write_bytes((src / "Sound" / "Beep.wav").read_bytes())
    g = import_game(src, ctx.library)
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    ran = {}

    class Dlg:
        def __init__(self, c, plan, parent, only_keys=None, **kw):
            ran["plan"], ran["keys"] = plan, only_keys

        def exec(self):      # what SyncDialog._start runs, with the dialog's selection
            sel = Selection.proposed(ran["plan"])
            sel.games = {k: v and k in ran["keys"] for k, v in sel.games.items()}
            ran["res"] = sync_core.run_plan(ran["plan"], sel, lib=ctx.library)
    monkeypatch.setattr(sync_dialog, "SyncDialog", Dlg)
    page = SimpleNamespace(ctx=ctx, reload=lambda: None, on_sync=None)   # opened without the PSP page
    manage_dialog.ManageDialog._update(page, SimpleNamespace(game_id=g.id))
    assert ran["keys"] == {g.id} and getattr(ran["plan"], "stick", None) is not None
    assert not ran["res"].failed, ran["res"].failed
    got = {q.name for q in card_root.rglob("*")}
    assert names.fat_name("café.wav") in got and "café.wav" not in got


def test_sidebar_puts_content_first_and_settings_last(ctx, qtbot):
    """Library, Discover, Game lists, PSP, Saves | Community, Support, Settings; page numbers stay the same."""
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    side = win.nav[0].parentWidget().layout()
    order = [side.itemAt(i).widget() for i in range(side.count())]
    texts = [w.label for w in order if w in win.nav]
    assert texts == ["Library", "Discover", "Game lists", "PSP", "Saves", "Community", "Support", "Settings"]
    rule = next(i for i, w in enumerate(order) if w is not None and w.objectName() == "NavRule")
    assert order.index(win.nav[3]) < rule < order.index(win.nav[6])
    win.show_page(4)
    assert win.stack.currentWidget() is win.settings and win.nav[4].isChecked()
    win.nav[5].click()
    assert win.stack.currentWidget() is win.lists


def test_settings_jump_chips_and_no_separate_rpg_maker_buttons_card(ctx, qtbot):
    from PySide6.QtWidgets import QLabel
    from pspurp.ui.settings_page import SettingsPage
    page = SettingsPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 620)
    page.show()
    qtbot.waitExposed(page)
    names = list(page.jump_chips)
    assert names == ["PSP", "Library", "RPG Maker", "Look", "Updates", "itch.io", "Translation", "Controls", "About"]
    # the chips stay put above the scroll
    assert page.jump_row.parentWidget() is page and not page.scroll.widget().isAncestorOf(page.jump_row)
    assert page.jump_chips["PSP"].isChecked()
    bar = page.scroll.verticalScrollBar()
    page.jump_chips["Translation"].click()
    card = dict(page._jumps)["Translation"]
    assert bar.value() == min(card.y(), bar.maximum()) and page.jump_chips["Translation"].isChecked()
    page.jump_chips["About"].click()                      # the end of the page: About stays lit
    assert page.jump_chips["About"].isChecked()
    bar.setValue(0)                                       # scrolling by hand lights the group in view
    assert page.jump_chips["PSP"].isChecked()
    bar.setValue(dict(page._jumps)["Look"].y() + 5)
    assert page.jump_chips["Look"].isChecked()
    # EasyRPG's buttons are the Controls presets' "RPG Maker default" now, not a card of their own
    texts = [lb.text() for lb in page.findChildren(QLabel)]
    assert "RPG Maker buttons" not in texts and "PSP buttons" not in texts
    assert page.controls_presets.easyrpg_default.count() >= 1
    assert not hasattr(page, "controls")


def test_text_prompt_is_off_while_empty_and_answers_stripped(ctx, qtbot, monkeypatch):
    from PySide6.QtWidgets import QDialog, QLabel
    from pspurp.ui import widgets
    dlg = widgets.TextPrompt(None, "New list", "Name of the new list:", ok="Create")
    qtbot.addWidget(dlg)
    assert dlg.windowTitle() == "New list" and dlg.ok_btn.text() == "Create"
    assert any(lb.objectName() == "Title" and lb.text() == "New list" for lb in dlg.findChildren(QLabel))
    assert not dlg.ok_btn.isEnabled()
    dlg.edit.setText("   ")
    assert not dlg.ok_btn.isEnabled()
    dlg.accept()                                          # Enter on an empty line does nothing
    assert dlg.result() != QDialog.DialogCode.Accepted
    dlg.edit.setText("  Cozy  ")
    assert dlg.ok_btn.isEnabled() and dlg.value() == "Cozy"
    # Cancel on the left, the main button on the right
    row = dlg.layout().itemAt(dlg.layout().count() - 1).layout()
    assert row.itemAt(0).widget() is dlg.cancel_btn and row.itemAt(row.count() - 1).widget() is dlg.ok_btn
    many = widgets.TextPrompt(None, "New roadmap item", "Description:", multiline=True, allow_empty=True)
    qtbot.addWidget(many)
    assert many.ok_btn.isEnabled() and many.value() == ""
    # through the helper: ask_new_list makes the list from the answer; cancelled = None
    from pspurp.ui import lists_ui

    def answer(d):
        d.edit.setText(" Picks ")
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(widgets.TextPrompt, "exec", answer)
    gl = lists_ui.ask_new_list(None, ctx)
    assert gl is not None and gl.name == "Picks"
    monkeypatch.setattr(widgets.TextPrompt, "exec", lambda d: QDialog.DialogCode.Rejected)
    assert lists_ui.ask_new_list(None, ctx) is None
    assert widgets.ask_text(None, "x") is None


def test_discover_support_button_is_not_a_second_heart(ctx, qtbot, monkeypatch):
    from pspurp.ui import discover_page, icons
    seen = []
    real = icons.icon
    monkeypatch.setattr(icons, "icon", lambda name, *a, **k: (seen.append(name), real(name, *a, **k))[1])
    page = discover_page.DiscoverPage(ctx)
    qtbot.addWidget(page)
    btn = page.details.support_btn
    assert btn.text() == "Support the developer" and "coin" in seen
    assert "coin" in icons.names() and not icons.pixmap("coin", 16).isNull()


def _rb_item(i, state="done", message="", error="", details=""):
    from types import SimpleNamespace
    return SimpleNamespace(state=state, title=f"Game {i}", message=message, error=error, details=details)


def test_rebuild_end_shows_a_notice_bar_not_a_box(ctx, qtbot, monkeypatch):
    """B-L2: no modal "Rebuild finished" box (the game page already says "Rebuilt ✓"): a note under the pages. A
    plain success hides itself; a failure keeps a Details… button that opens the error with its details."""
    from pspurp.ui import main_window as mw, rebuild_queue
    boxes = []
    monkeypatch.setattr(mw, "show_info", lambda *a, **k: boxes.append(("info", a)))
    monkeypatch.setattr(mw, "show_error", lambda *a, **k: boxes.append(("error", a, k)))
    monkeypatch.setattr(mw, "REBUILD_NOTICE_MS", 50)
    win = mw.MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    bar = win.rebuild_notice
    win._rebuilds_drained([_rb_item(0)])
    assert boxes == [] and bar.isVisible() and bar.chip.kind == "ok" and not bar.action_btn.isVisibleTo(bar)
    assert bar.text.text().startswith("Rebuilt: Game 0.")
    qtbot.waitUntil(lambda: not bar.isVisible(), timeout=3000)          # goes away on its own
    win._rebuilds_drained([_rb_item(0), _rb_item(1, rebuild_queue.FAILED, error="disk full", details="tb")])
    assert boxes == [] and bar.isVisible() and bar.chip.kind == "warn" and bar.action_btn.isVisibleTo(bar)
    qtbot.wait(150)
    assert bar.isVisible()                                              # a failure stays until closed
    bar.action_btn.click()
    assert boxes[0][0] == "error" and "Game 1: disk full" in boxes[0][1][1] and boxes[0][1][2] == "tb"
    assert boxes[0][2]["title"] == "Some rebuilds didn't work"
    win._rebuilds_drained([_rb_item(0, message="Kept the old music")])     # a note: Details… shows it in a box
    bar.action_btn.click()
    assert boxes[1][0] == "info" and "Kept the old music" in boxes[1][1][2]


def test_dragging_a_file_over_the_window_shows_the_drop_overlay(ctx, qtbot, tmp_path, monkeypatch):
    """B-L6: a file dragged over the window dims the page under "Drop to add to your library" at once; leaving
    or dropping takes it away, and the drop still opens Add game with the file."""
    from PySide6.QtCore import QMimeData, QPointF, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    from PySide6.QtWidgets import QLabel
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    added = []
    monkeypatch.setattr(win, "add_game", added.append)
    f = tmp_path / "game.zip"
    f.write_bytes(b"x")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(f))])
    ov = win.drop_overlay
    assert not ov.isVisible()
    a = Qt.DropAction.CopyAction
    enter = QDragEnterEvent(QPointF(400, 300), a, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    win.dragEnterEvent(enter)
    assert enter.isAccepted() and ov.isVisible() and ov.geometry() == win.stack.rect()
    assert "Drop to add to your library" in [w.text() for w in ov.findChildren(QLabel)]
    assert ov.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) and ov.property("overlay") == "true"
    win.dragLeaveEvent(None)
    assert not ov.isVisible()
    win.dragEnterEvent(QDragEnterEvent(QPointF(400, 300), a, mime, Qt.MouseButton.LeftButton,
                                       Qt.KeyboardModifier.NoModifier))
    win.dropEvent(QDropEvent(QPointF(400, 300), a, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    assert not ov.isVisible()
    qtbot.waitUntil(lambda: bool(added), timeout=2000)
    assert added == [[f]]
    plain = QMimeData()
    plain.setText("not a file")
    win.dragEnterEvent(QDragEnterEvent(QPointF(400, 300), a, plain, Qt.MouseButton.LeftButton,
                                       Qt.KeyboardModifier.NoModifier))
    assert not ov.isVisible()                                          # only files light it up


def test_style_sheets_use_bold_not_semibold():
    # B-X2: a sans font without a SemiBold face makes Qt pick an odd one for 600 (Nimbus Sans Bold Italic on Linux)
    import re
    ui = Path(__file__).resolve().parent.parent / "pspurp" / "ui"
    bad = [f"{p.name}:{n}" for p in sorted(ui.rglob("*.py"))
           for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
           if re.search(r"font-weight:\s*[1-68]00\b", line)]
    assert not bad, bad
