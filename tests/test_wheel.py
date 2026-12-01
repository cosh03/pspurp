import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, QPointF, QSize, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QListWidget, QListView  # noqa: E402

from pspurp.ui import wheel  # noqa: E402


def test_wheel_pixels():
    assert wheel.wheel_pixels(-120, 0, 0, 0) == (-wheel.STEP, 0)          # one notch down
    assert wheel.wheel_pixels(240, 0, 0, 0) == (2 * wheel.STEP, 0)
    assert wheel.wheel_pixels(-120, 0, -7, 0) == (-7, 0)                  # trackpad pixels win
    assert wheel.wheel_pixels(-40, 0, 0, 0) == (-16, 0)                   # high-resolution wheels


def _wheel(widget, angle_y, pixel_y=0):
    pos = QPointF(10, 10)
    ev = QWheelEvent(pos, widget.mapToGlobal(pos), QPoint(0, pixel_y), QPoint(0, angle_y),
                     Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, ev)


def test_one_notch_scrolls_step_pixels_in_a_tile_grid(qtbot):
    wheel.install(QApplication.instance())
    v = QListWidget()
    v.setViewMode(QListView.ViewMode.IconMode)
    v.setGridSize(QSize(160, 150))   # big tiles
    for i in range(300):
        v.addItem(f"game {i}")
    v.resize(400, 300)
    qtbot.addWidget(v)
    v.show()
    qtbot.waitExposed(v)
    bar = v.verticalScrollBar()
    assert bar.maximum() > 0
    _wheel(v.viewport(), -120)
    assert v.verticalScrollMode() == QListView.ScrollMode.ScrollPerPixel
    assert bar.value() == wheel.STEP
    _wheel(v.viewport(), 0, pixel_y=-5)     # trackpad
    assert bar.value() == wheel.STEP + 5
    _wheel(v.viewport(), 1200)              # back past the top: clamped
    assert bar.value() == 0
