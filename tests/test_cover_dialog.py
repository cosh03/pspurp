"""Change cover… dialog: what the info line says once the itch.io page has been read."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image  # noqa: E402

from pspurp.core import Library, Settings, import_game  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.cover_dialog import CoverChoices, CoverDialog  # noqa: E402

from conftest import make_game  # noqa: E402


@pytest.fixture
def dlg(tmp_path, qapp, monkeypatch, qtbot):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    c = AppContext(s, Library(tmp_path / "lib"))
    rec = import_game(make_game(tmp_path / "src", "Cover Quest"), c.library)
    d = CoverDialog(c, rec.id)      # no itch page, not signed in: no lookup runs
    qtbot.addWidget(d)
    return d


def test_pictures_listed_but_not_downloaded_is_not_no_pictures(dlg):
    dlg._loaded(CoverChoices(cover_url="https://img/c.png", screenshots=["https://img/s1.png"]))
    assert dlg.grid.count() == 0 and not dlg.use_btn.isEnabled()
    assert "couldn't be downloaded" in dlg.info.text() and "no pictures" not in dlg.info.text()


def test_unreadable_downloads_dont_promise_a_choice(dlg, tmp_path):
    bad = tmp_path / "c.png"
    bad.write_bytes(b"not a picture")
    dlg._loaded(CoverChoices(cover_url="u", files={"u": bad}))
    assert dlg.grid.count() == 0
    assert "Pick the itch.io cover" not in dlg.info.text()


def test_page_without_pictures_and_with_pictures(dlg, tmp_path):
    dlg._loaded(CoverChoices())
    assert "has no pictures" in dlg.info.text()
    good = tmp_path / "s.png"
    Image.new("RGB", (40, 30), (1, 2, 3)).save(good)
    dlg._loaded(CoverChoices(cover_url="c", screenshots=["s"], files={"s": good}, note="Found on itch.io: x"))
    assert dlg.grid.count() == 1 and dlg.grid.item(0).text() == "Screenshot 1"
    assert dlg.info.text().startswith("Found on itch.io: x") and "Pick the itch.io cover" in dlg.info.text()


def test_page_read_failure_reads_as_sentences(dlg):
    from pspurp.core.itch import OFFLINE_MSG
    dlg._failed(OFFLINE_MSG, "")
    t = dlg.info.text()
    assert t == f"The itch.io page couldn't be read. {OFFLINE_MSG} You can still pick a picture file."
    assert ".)" not in t and ")." not in t
    dlg._failed("HTTP 503", "")
    assert dlg.info.text() == "The itch.io page couldn't be read. HTTP 503. You can still pick a picture file."
    dlg._failed("", "")
    assert dlg.info.text() == "The itch.io page couldn't be read. You can still pick a picture file."


def test_reason_without_a_page_is_shown_alone(dlg):
    dlg._loaded(CoverChoices(note="Sign in to itch.io (Discover) to look for this game's page, or pick a picture file."))
    assert dlg.info.text().startswith("Sign in to itch.io") and "no pictures" not in dlg.info.text()


def test_has_a_heading_and_the_dialog_margins(dlg):
    from PySide6.QtWidgets import QLabel
    from pspurp.ui.widgets import DIALOG_MARGINS
    m = dlg.layout().contentsMargins()
    assert (m.left(), m.top(), m.right(), m.bottom()) == DIALOG_MARGINS
    assert any(lbl.text() == "Change cover" and lbl.objectName() == "Title" for lbl in dlg.findChildren(QLabel))


def test_controls_dialogs_use_the_dialog_margins():
    """The controls editor's dialogs lay out like every other dialog (not the style's tight ~9 px)."""
    import ast
    import inspect
    import textwrap
    from pspurp.ui import controls_editor as CE
    for cls in (CE.ActionPicker, CE.BindGameControlDialog, CE.ControlsEditorDialog, CE.AssignGamesDialog):
        src = inspect.getsource(cls.__init__)
        calls = {n.func.id for n in ast.walk(ast.parse(textwrap.dedent(src)))
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert "dialog_layout" in calls and "QVBoxLayout(self)" not in src, cls.__name__


def test_every_dialog_sets_its_margins():
    """No dialog is left with the style's tight ~9 px margins: each QDialog in pspurp/ui lays out with
    dialog_layout, or (a viewer, the welcome) sets its own margins right on its main layout."""
    import ast
    import pathlib
    import re
    tight = []
    for path in sorted(pathlib.Path("pspurp/ui").glob("*.py")):
        text = path.read_text()
        for cls in ast.walk(ast.parse(text)):
            if not (isinstance(cls, ast.ClassDef)
                    and any(getattr(b, "id", getattr(b, "attr", "")) == "QDialog" for b in cls.bases)):
                continue
            src = ast.get_source_segment(text, cls)
            m = re.search(r"(\w+) = Q(?:VBox|HBox|Grid|Form)Layout\(self\)", src)
            if m and f"{m.group(1)}.setContentsMargins(" not in src:
                tight.append(f"{path.name}:{cls.name}")
            elif not m and "dialog_layout(self" not in src:
                tight.append(f"{path.name}:{cls.name} (no main layout found)")
    assert not tight, tight


def _dialog_classes():
    import ast
    import pathlib
    for path in sorted(pathlib.Path("pspurp/ui").glob("*.py")):
        text = path.read_text()
        for cls in ast.walk(ast.parse(text)):
            if (isinstance(cls, ast.ClassDef) and cls.name != "_JobDialog"
                    and any(getattr(b, "id", getattr(b, "attr", "")) in ("QDialog", "_JobDialog") for b in cls.bases)):
                yield path.name, cls.name, ast.get_source_segment(text, cls)


# a viewer with Previous / Next (Esc closes), and the game page whose title is an editable field over its info line
NO_DIALOG_CHROME = {"ScreenshotViewer"}
OWN_HEADING = {"GameDetailDialog"}


def test_every_dialog_has_a_heading_and_the_shared_footer():
    """B-X3 / B-X4: every dialog opens with a title and a muted line under it, and its buttons sit in one
    dialog_footer row: Cancel / Close on the left, the main button on the right (no QDialogButtonBox, whose order
    follows the platform)."""
    names, bad = set(), []
    for fname, name, src in _dialog_classes():
        names.add(name)
        if name in NO_DIALOG_CHROME:
            continue
        where = f"{fname}:{name}"
        if "dialog_footer(" not in src or "QDialogButtonBox" in src:
            bad.append(f"{where}: footer")
        if name not in OWN_HEADING and "dialog_header(" not in src and not (
                "title_label(" in src and "subtitle_label(" in src):
            bad.append(f"{where}: heading")
        if name not in OWN_HEADING and "section_label(" in src and "dialog_header(" not in src:
            bad.append(f"{where}: section_label as the heading")
    assert not bad, bad
    assert NO_DIALOG_CHROME | OWN_HEADING <= names     # an exemption for a dialog that's gone fails here


def test_dialog_footer_puts_cancel_left_and_the_main_button_right(qtbot):
    from PySide6.QtWidgets import QDialog, QPushButton
    from pspurp.ui.widgets import cancel_button, dialog_footer, dialog_layout, primary_button
    d = QDialog()
    qtbot.addWidget(d)
    lay = dialog_layout(d)
    cancel, side, main = cancel_button(d), QPushButton("Side"), primary_button("Go")
    lay.addLayout(dialog_footer(main, cancel=cancel, left=[side]))
    d.resize(500, 120)
    d.show()
    qtbot.waitExposed(d)
    assert cancel.x() < side.x() < main.x()
    assert main.geometry().right() > d.width() - 60 and cancel.x() < 60
    with qtbot.waitSignal(d.rejected, timeout=1000):
        cancel.click()


def test_cover_dialog_footer_and_heading(dlg, qtbot):
    """Cover put Cancel next to its main button on the right (B-X3); its info line is the muted subtitle (B-X4)."""
    from PySide6.QtWidgets import QPushButton
    dlg.resize(720, 480)
    dlg.show()
    qtbot.waitExposed(dlg)
    cancel = next(b for b in dlg.findChildren(QPushButton) if b.text() == "Cancel")
    assert cancel.x() < dlg.file_btn.x() < dlg.use_btn.x()
    assert dlg.info.objectName() == "Subtitle"
    assert "–" not in dlg.windowTitle()


def test_one_picture_filter_for_cover_and_icon():
    """Change cover and the game page take the same pictures; RPG Maker's .xyz only where it can be read."""
    from pspurp.ui.image_tools import image_filter
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.bmp", "*.gif", "*.webp"):
        assert ext in image_filter() and ext in image_filter(xyz=True)
    assert "*.xyz" not in image_filter() and "*.xyz" in image_filter(xyz=True)
