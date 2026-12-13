"""Library / game details / lists edge cases found by the page sweep (pytest-qt, offscreen)."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from pspurp.core import Library, Settings, import_game  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.game_detail import GameDetailDialog  # noqa: E402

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
    c.itch_http = FakeHttp()
    return c


@pytest.fixture
def rec(ctx, tmp_path):
    return import_game(make_game(tmp_path / "src", "Sweep Quest"), ctx.library)


def test_detail_meta_shows_markup_in_the_source_name_as_text(ctx, qtbot, rec):
    rec.source = "Quest <b>v2</b> & more.zip"
    rec.itch_url = 'https://a.itch.io/q?x="1"&y=2'
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    from PySide6.QtGui import QTextDocument
    doc = QTextDocument()
    doc.setHtml(dlg.meta.text())
    plain = doc.toPlainText()
    assert "from “Quest <b>v2</b> & more.zip”" in plain
    assert "Open on itch.io" in plain
    from pspurp.core import dates     # the date as the Library's list rows write it, not "2025-06-11"
    assert f"added {dates.local_text(rec.added)}" in plain and rec.added[:10] not in plain
    import re   # the link keeps the whole URL (a quote in it no longer ends the attribute)
    assert re.search(r'href="([^"]*)"', dlg.meta.text()).group(1) == 'https://a.itch.io/q?x=&quot;1&quot;&amp;y=2'


def test_grid_corner_chips_never_overlap_on_the_narrowest_card(ctx):
    from pspurp.core import storage
    from pspurp.ui.library_page import PC_ONLY_CHIP, UPDATE_CHIP, GameDelegate
    room = GameDelegate.card_min() - 2 * GameDelegate.PAD     # the picture's width
    for left, right in [(PC_ONLY_CHIP, c) for c in ("Crashed", "Error", "Out of memory")] + \
                       [(f, UPDATE_CHIP) for f in storage.STATE_CHIP.values()]:
        a, b = GameDelegate.corner_pair(left, right, room)
        assert a and b
        assert theme.badge_width(a) + theme.badge_width(b) + 12 <= room, (left, right, a, b)
    # wide cards keep the full words; a lone chip is never shortened
    assert GameDelegate.corner_pair(PC_ONLY_CHIP, "Out of memory", 400) == (PC_ONLY_CHIP, "Out of memory")
    assert GameDelegate.corner_pair("PSP version only", "", room) == ("PSP version only", "")


def test_list_row_chips_leave_the_title_its_room(ctx):
    from pspurp.ui.library_page import LIST_TITLE_MIN, GameDelegate
    chips = [("Ready, with notes", "warn"), ("LÖVE (experimental)", "warn"), ("Not on PSP", "neutral"),
             ("PSP version only", "neutral"), ("Update available", "accent"), ("PC only", "neutral"),
             ("Out of memory", "danger"), ("2 languages", "accent")]
    tx = 150
    placed, cx = GameDelegate.list_chips(chips, 700, tx + LIST_TITLE_MIN)
    assert [c[0] for c in placed[:2]] == ["Ready, with notes", "LÖVE (experimental)"]
    assert len(placed) < len(chips)                       # the rest didn't fit and were left out
    assert min(x for _t, _k, x in placed) >= tx + LIST_TITLE_MIN and cx >= tx + LIST_TITLE_MIN - 8
    xs = sorted((x, x + theme.badge_width(t)) for t, _k, x in placed)
    assert all(a[1] <= b[0] for a, b in zip(xs, xs[1:]))  # chips don't overlap each other
    placed, _ = GameDelegate.list_chips(chips, 2000, tx + LIST_TITLE_MIN)
    assert len(placed) == len(chips)                      # a wide row shows them all


def test_library_search_ignores_case_accents_width_and_word_order(ctx, qtbot, tmp_path):
    from pspurp.ui.library_page import LibraryPage
    for i, t in enumerate(("Pokémon Quest", "A Quiet Winter Walk Home", "ＭｔＦ 妹抖行动")):
        r = import_game(make_game(tmp_path / f"src{i}", f"G{i}"), ctx.library)
        ctx.library.set_title(r.id, t)
    ctx.library_changed.emit()
    page = LibraryPage(ctx)
    qtbot.addWidget(page)

    def shown(q):
        page.search.setText(q)
        return sorted(page.proxy.index(i, 0).data() for i in range(page.proxy.rowCount()))
    assert shown("pokemon") == ["Pokémon Quest"]
    assert shown("POKÉ") == ["Pokémon Quest"]
    assert shown("walk winter") == ["A Quiet Winter Walk Home"]
    assert shown("mtf") == ["ＭｔＦ 妹抖行动"]
    assert shown("妹抖") == ["ＭｔＦ 妹抖行动"]
    assert shown("winter zzz") == []
    assert len(shown("")) == 3


def test_detail_notes_save_once_typing_pauses_and_on_close(ctx, qtbot, rec, monkeypatch):
    saves = []
    real = ctx.library.save
    monkeypatch.setattr(ctx.library, "save", lambda: (saves.append(1), real()))
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    for ch in "found the door":
        dlg.notes.insertPlainText(ch)
    assert saves == []                                  # not one whole-library write per key
    qtbot.waitUntil(lambda: ctx.library.get(rec.id).notes == "found the door", timeout=3000)
    assert len(saves) == 1
    dlg.notes.insertPlainText("!")
    dlg.reject()                                        # closing doesn't lose the last keys
    assert ctx.library.get(rec.id).notes == "found the door!" and len(saves) == 2
    from pspurp.core import Library
    assert Library(ctx.library.root).get(rec.id).notes == "found the door!"


def test_detail_notes_after_remove_dont_raise(ctx, qtbot, rec, monkeypatch):
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    dlg.notes.insertPlainText("bye")
    monkeypatch.setattr("pspurp.ui.game_detail.confirm", lambda *a, **k: True)
    dlg._remove()
    assert rec.id not in ctx.library and dlg.removed


def test_detail_picture_buttons_need_a_picture(ctx, qtbot, rec, monkeypatch):
    errors = []
    monkeypatch.setattr("pspurp.ui.game_detail.show_error", lambda *a, **k: errors.append(a))
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert dlg.current_image is not None and dlg.use_icon.isEnabled() and dlg.use_bg.isEnabled()
    # the game's files went (freed / deleted): nothing to cut an icon from, the buttons say so
    import shutil
    shutil.rmtree(ctx.library.game_dir(rec.id))
    dlg._fill_sources()
    assert dlg.source_combo.count() == 0 and dlg.current_image is None
    assert not dlg.use_icon.isEnabled() and not dlg.use_bg.isEnabled() and not dlg.reset_box_btn.isEnabled()
    assert "Pick a picture first" in dlg.use_icon.toolTip()
    assert errors == []


def test_detail_opens_quietly_when_the_icon_picture_is_gone(ctx, qtbot, rec, tmp_path, monkeypatch):
    errors = []
    monkeypatch.setattr("pspurp.ui.game_detail.show_error", lambda *a, **k: errors.append(a))
    rec.icon_source = str(tmp_path / "moved-away.png")      # an absolute picture that isn't there any more
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert errors == []                                     # no error box before the dialog is even shown
    assert dlg.current_image is None and not dlg.use_icon.isEnabled()
    dlg.source_combo.setCurrentIndex(dlg.source_combo.count() - 1)   # picking a real one works again
    assert dlg.current_image is not None and dlg.use_icon.isEnabled()


def _fits(lb):
    return lb.heightForWidth(lb.width()) <= lb.height()


def test_empty_state_text_is_not_clipped_once_styled(ctx, qtbot):
    # the style sheet gives the text its real (bigger) font only when shown: the wrapped height must follow
    from pspurp.ui.discover_page import set_empty_text
    from pspurp.ui.lists_page import ComingSoonPage
    from pspurp.ui.main_window import MainWindow
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    win.resize(1100, 760)
    qtbot.wait(50)
    from PySide6.QtWidgets import QLabel
    lb = win.library.empty.findChild(QLabel, "Subtitle")
    assert lb.isVisible() and _fits(lb), (lb.height(), lb.heightForWidth(lb.width()))
    # a longer text set later (Discover's error states) refits too
    err = win.discover.error
    set_empty_text(err, "Couldn't reach itch.io. " * 8)
    elb = err.findChild(QLabel, "Subtitle")
    assert elb.minimumHeight() >= elb.heightForWidth(400)
    page = ComingSoonPage("Soon", "lists", "One line about a section that isn't built yet, long enough to wrap twice.")
    qtbot.addWidget(page)
    page.show()
    qtbot.wait(20)
    texts = [w for w in page.findChildren(type(lb)) if w.text().startswith("One line")]
    assert texts and _fits(texts[0])


def test_detail_controls_line_names_the_default_preset_once(ctx, qtbot, rec):
    from pspurp.core import controls
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    if controls.summary(ctx.library, rec):
        pytest.skip("this game has its own controls")
    p = controls.find_preset(controls.DEFAULT_PRESET["easyrpg"], ctx.library, "easyrpg")
    assert dlg._controls_line() == f"Controls — {p.name} (the player's own)."
    assert dlg._controls_line().count("default") <= 1
