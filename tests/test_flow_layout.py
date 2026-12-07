"""FlowLayout (Discover tag chips, shared-list game grid): re-filling it lays the new widgets out (offscreen)."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QSize  # noqa: E402
from PySide6.QtWidgets import QApplication, QStackedWidget, QVBoxLayout, QWidget  # noqa: E402

from pspurp.ui.discover_page import FlowLayout  # noqa: E402


class _Box(QWidget):
    def sizeHint(self):  # noqa: N802
        return QSize(100, 50)


def test_refill_while_hidden_lays_out_new_widgets():
    """Community › Lists › a list, back, the list again: its grid is re-filled while its page is hidden. Qt's
    addWidget doesn't invalidate a Python layout, so the 2nd fill used to leave every tile at 0,0 (only the last
    game of the list visible)."""
    app = QApplication.instance() or QApplication([])

    def pump():
        for _ in range(10):
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    stack, browse, detail = QStackedWidget(), QWidget(), QWidget()
    stack.addWidget(browse)
    stack.addWidget(detail)
    host = QWidget()
    col = QVBoxLayout(detail)
    col.addWidget(host)
    col.addStretch(1)
    flow = FlowLayout(host, 10, 10)
    stack.resize(500, 400)
    stack.show()
    pump()
    for _ in range(3):
        stack.setCurrentIndex(0)
        pump()
        while flow.count():
            flow.takeAt(0).widget().deleteLater()
        boxes = [_Box() for _ in range(6)]
        for b in boxes:
            flow.addWidget(b)
        stack.setCurrentIndex(1)
        pump()
        assert len({b.geometry().topLeft().toTuple() for b in boxes}) == 6
        assert boxes[4].geometry().topLeft().toTuple() == (0, 60)   # 4 per line at 500 px, then it wraps
    stack.close()
