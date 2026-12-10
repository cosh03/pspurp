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
    import re   # the link keeps the whole URL (a quote in it no longer ends the attribute)
    assert re.search(r'href="([^"]*)"', dlg.meta.text()).group(1) == 'https://a.itch.io/q?x=&quot;1&quot;&amp;y=2'
