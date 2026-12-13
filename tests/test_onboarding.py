"""First-run guide: steps, skip, persisted progress, re-open from Settings; RTP section of Settings; no layout
problems at the minimum window size (light and dark)."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from pspurp.core import Layout, Library, Settings, rtp_install  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.main_window import MainWindow  # noqa: E402
from pspurp.ui.onboarding import STEPS, OnboardingDialog, onboarding_needed  # noqa: E402

from test_layout_guard import MIN_SIZE, layout_problems  # noqa: E402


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
    c.itch_http = FakeHttp()
    # never touch the network from the guide: the download job is a no-op here
    monkeypatch.setattr(c, "download_rtp", lambda keys=None, force=False: c.rtp_changed.emit())
    return c


def test_guide_is_needed_only_once(ctx):
    assert onboarding_needed(ctx.settings)
    ctx.settings.extra["welcomed"] = True          # someone who saw the old short welcome
    assert not onboarding_needed(ctx.settings)


def test_steps_persist_and_skip_finishes(ctx, qtbot):
    dlg = OnboardingDialog(ctx)
    qtbot.addWidget(dlg)
    dlg.show()
    assert dlg.step == 0 and "1 of 7" in dlg.step_label.text()
    from pspurp.core.systems import SYSTEMS
    # what PSPURP takes: a chip per system, experimental ones in the warn colour (the Library cards' look)
    assert [(c.text(), c.kind) for c in dlg.format_chips] == \
        [(s.label, "warn" if s.experimental else "neutral") for s in sorted(SYSTEMS.values(), key=lambda s: s.experimental)]
    dlg.next_btn.click()
    dlg.next_btn.click()
    assert dlg.step == 2 and Settings.load().extra["onboarding"] == {"step": 2}
    assert dlg.rtp_consent.isChecked()
    # declining the download switches the setting off when leaving the step
    dlg.rtp_consent.setChecked(False)
    dlg.next_btn.click()
    assert Settings.load().auto_rtp is False and dlg.step == 3
    dlg.skip_btn.click()
    assert dlg.result() == dlg.DialogCode.Accepted and dlg.action == ""
    assert Settings.load().extra["onboarding"]["done"] is True
    assert not onboarding_needed(ctx.settings)


def test_resume_then_done_actions(ctx, qtbot):
    ctx.settings.extra["onboarding"] = {"step": 5}
    dlg = OnboardingDialog(ctx)
    qtbot.addWidget(dlg)
    dlg.show()
    assert dlg.step == 5                                # resumes where the user left
    dlg.next_btn.click()
    assert dlg.step == 6 and dlg.next_btn.text() == "Finish" and not dlg.skip_btn.isVisible()
    dlg.add_btn.click()
    assert dlg.action == "add" and Settings.load().extra["onboarding"]["done"] is True
    # re-opened from Settings: starts from the first step, choices are kept
    dlg2 = OnboardingDialog(ctx, resume=False)
    qtbot.addWidget(dlg2)
    assert dlg2.step == 0
    dlg2.go(1)
    dlg2.choice_launcher.radio.setChecked(True)
    assert Settings.load().layout == Layout.PSPURP
    dlg2.go(6)
    dlg2.discover_btn.click()
    assert dlg2.action == "discover"


def test_main_window_opens_guide_from_settings(ctx, qtbot, monkeypatch):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    opened = []
    monkeypatch.setattr(win, "show_onboarding", lambda: opened.append(1))
    win.settings.welcome_requested.emit()
    assert opened == [1]
    win.after_onboarding("discover")
    assert win.stack.currentIndex() == 1


def test_settings_page_follows_choices_made_in_the_guide(ctx, qtbot):
    """The guide (opened again from Settings) saves its own choices: Settings must show them afterwards, and a later
    change on Settings must not write the old translation provider back."""
    from pspurp.core.translate.providers import ProviderConfig
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    page = win.settings
    assert page.pspurp.isChecked() and page.translation.radios["claude-code"].isChecked()
    dlg = OnboardingDialog(ctx, win, resume=False)
    qtbot.addWidget(dlg)
    dlg.choice_per_game.radio.setChecked(True)
    dlg.translation.radios["anthropic"].setChecked(True)
    assert ctx.settings.layout == Layout.PER_GAME
    assert page.per_game.isChecked() and not page.pspurp.isChecked()
    assert page.translation.radios["anthropic"].isChecked()
    assert page.translation.panels["anthropic"].isVisibleTo(page.translation)
    assert not page.translation.panels["claude-code"].isVisibleTo(page.translation)
    page.translation._save_custom()          # any later save on Settings keeps the guide's provider
    assert ProviderConfig.from_settings(Settings.load()).kind == "anthropic"
    ctx.settings.check_updates, ctx.settings.game_updates = True, False
    ctx.save_settings()
    assert page.updates_cb.isChecked() and not page.game_updates_cb.isChecked()


def test_settings_rtp_section_shows_packs(ctx, qtbot, tmp_path):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    sp = win.settings
    assert set(sp.pack_rows) == set(rtp_install.PACKS)
    row = sp.pack_rows["2003-en"]
    assert "Not downloaded" in row.state.text() and "12.7 MB" in row.state.text()
    assert row.download.isVisibleTo(sp) and not row.remove.isVisibleTo(sp)
    # a pack appears as installed with its size
    d = rtp_install.pack_dir("2003-en")
    for f in ("CharSet", "ChipSet", "Music", "Sound", "System", "Title"):
        (d / f).mkdir(parents=True)
    (d / "Sound" / "x.wav").write_bytes(b"x" * 2048)
    (d / "manifest.json").write_text('{"key": "2003-en", "label": "x", "size_bytes": 2048, "file_count": 1, "installed": "now"}')
    ctx.rtp_changed.emit()
    assert "Installed" in row.state.text() and "1 files" in row.state.text()
    assert row.remove.isVisibleTo(sp) and row.redownload.isVisibleTo(sp) and not row.download.isVisibleTo(sp)
    sp.auto_rtp_cb.setChecked(False)
    assert Settings.load().auto_rtp is False
    assert sp.rtp_fill_btn.text() == "Check all games" and not sp.rtp_fill_btn.isEnabled()   # no games yet


@pytest.mark.parametrize("dark", [False, True])
def test_guide_steps_have_no_layout_problems_at_minimum_size(ctx, qtbot, qapp, dark):
    theme.apply(qapp, dark=dark)
    dlg = OnboardingDialog(ctx)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.resize(*MIN_SIZE)
    problems = {}
    for i in range(len(STEPS)):
        dlg.go(i)
        qtbot.wait(120)
        dlg.repaint()
        found = layout_problems(dlg)
        if found:
            problems[STEPS[i]] = found
        assert dlg.next_btn.mapTo(dlg, dlg.next_btn.rect().bottomLeft()).y() <= dlg.height()
    assert not problems, problems
    theme.apply(qapp, dark=False)


def test_guide_opened_from_settings_is_let_go(ctx, qtbot, monkeypatch, tmp_path):
    """Each "Show the welcome guide again" made a new dialog that stayed alive (a child of the window), still
    listening to card / RTP signals; after it is deleted, a card change must not reach it."""
    from PySide6.QtCore import QCoreApplication, QEvent
    from pspurp.core import card_from_path
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    monkeypatch.setattr(OnboardingDialog, "exec", lambda self: 0)
    for _ in range(3):
        win.show_onboarding()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert win.findChildren(OnboardingDialog) == []
    root = tmp_path / "card"
    (root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(root))     # used to raise in a slot of a deleted guide
    ctx.rtp_changed.emit()


def test_check_all_games_message_stays_short_for_a_big_library(ctx, qtbot, monkeypatch):
    """"Check all games" listed every fixed game in one message box: hundreds of names made it taller than the
    screen (its OK button out of reach)."""
    from pspurp.core.importer import FixResult
    from pspurp.ui import settings_page as SP
    from pspurp.ui.widgets import name_list
    res = FixResult(fixed=[f"Game {i}" for i in range(300)], failed={f"Bad {i}": "no RTP" for i in range(40)})
    monkeypatch.setattr(SP, "fix_all_rtp", lambda *a, **k: res)
    shown = []
    monkeypatch.setattr(SP, "show_info", lambda _p, title, text: shown.append(text))
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.settings._fill_rtp_all()
    qtbot.waitUntil(lambda: bool(shown))
    text = shown[0]
    assert "Game 7," not in text and "Game 7 and 292 more" in text and "Bad 7 (no RTP) and 32 more" in text
    assert text.count("Game ") <= 8
    assert name_list(["a", "b"]) == "a, b" and name_list(list("abcd"), limit=2, sep="\n") == "a\nb\n…and 2 more"


def test_settings_cancel_buttons_stay_wired_once(ctx, qtbot, monkeypatch):
    """Every "Check all games" / library move connected its Cancel button again: after a few runs one click cancelled
    every old job too (and kept them alive). Now Cancel is wired once and stops the job that runs."""
    import time as _time
    from PySide6.QtCore import SIGNAL
    from pspurp.core.importer import FixResult
    from pspurp.core.jobs import Cancelled
    from pspurp.ui import settings_page as SP
    monkeypatch.setattr(SP, "show_info", lambda *a, **k: None)
    monkeypatch.setattr(SP, "fix_all_rtp", lambda *a, **k: FixResult(fixed=[], failed={}))
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    page = win.settings
    for _ in range(3):
        page._fill_rtp_all()
        qtbot.waitUntil(lambda: page.rtp_job is None)
    sig = SIGNAL("cancel_requested()")
    assert page.rtp_progress.receivers(sig) == 1 and page.move_progress.receivers(sig) == 1

    def slow(*a, cancel=None, **k):
        t0 = _time.monotonic()
        while not cancel.cancelled and _time.monotonic() - t0 < 10:
            _time.sleep(0.01)
        raise Cancelled()
    monkeypatch.setattr(SP, "fix_all_rtp", slow)
    page._fill_rtp_all()
    assert page.rtp_job is not None
    page.rtp_progress.cancel_requested.emit()
    qtbot.waitUntil(lambda: page.rtp_job is None, timeout=5000)
    assert not page.rtp_progress.isVisible()


def test_guide_texts_follow_the_library_and_the_engine(ctx, qtbot, tmp_path):
    from pspurp.core import import_game
    from pspurp.ui.settings_page import engine_mb
    from conftest import make_game
    dlg = OnboardingDialog(ctx, resume=False)
    qtbot.addWidget(dlg)
    assert dlg.add_btn.text() == "Add your first game"
    from PySide6.QtWidgets import QLabel
    assert any(f"about {engine_mb()} per game" in lb.text() for lb in dlg.choice_per_game.findChildren(QLabel))
    import_game(make_game(tmp_path / "g", "Tiny Quest"), ctx.library)
    again = OnboardingDialog(ctx, resume=False)      # opened again from Settings with games in the library
    qtbot.addWidget(again)
    assert again.add_btn.text() == "Add a game"


def test_claude_code_version_stays_after_a_refresh(ctx, qtbot, monkeypatch):
    """The version found once was dropped by the next refresh (saving a key, any settings change)."""
    from pspurp.ui import settings_page as SP
    monkeypatch.setattr(SP.translate, "find_claude", lambda: "/opt/claude")
    monkeypatch.setattr(SP, "claude_version", lambda p: "2.1.0 (Claude Code)")
    ts = SP.TranslationSettings(ctx)
    qtbot.addWidget(ts)
    qtbot.waitUntil(lambda: "2.1.0" in ts.claude_state.text())
    ts._refresh()
    assert ts.claude_state.text() == "Found at /opt/claude · 2.1.0 (Claude Code)"   # no ((nested)) brackets


@pytest.mark.parametrize("dark", [False, True])
def test_welcome_fits_the_default_size_without_scrolling(ctx, qtbot, qapp, dark):
    """B-L10: the guide's first page fits its default 880x600 (it used to cut the Sync row): short copy, the
    formats as centred chips."""
    from PySide6.QtWidgets import QScrollArea
    theme.apply(qapp, dark=dark)
    dlg = OnboardingDialog(ctx, resume=False)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.resize(880, 600)
    assert (dlg.width(), dlg.height()) == (880, 600)
    qtbot.wait(120)
    scroll = dlg.stack.widget(0).findChild(QScrollArea)
    assert scroll is not None and scroll.verticalScrollBar().maximum() == 0, scroll.verticalScrollBar().maximum()
    first, last = dlg.format_chips[0], dlg.format_chips[-1]
    host = first.parentWidget()
    left = min(c.x() for c in dlg.format_chips if c.y() == first.y())
    right = max(c.x() + c.width() for c in dlg.format_chips if c.y() == first.y())
    assert abs(left - (host.width() - right)) <= 2                      # the chip line is centred
    assert last.isVisible()
    theme.apply(qapp, dark=False)
