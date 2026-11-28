"""First-run welcome: three short steps, skippable."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from . import icons, theme
from .widgets import button, primary_button, subtitle_label, title_label


class WelcomeDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Welcome to RPG Pocket")
        self.setFixedWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 30, 32, 24)
        lay.setSpacing(16)
        ic = QLabel()
        ic.setPixmap(icons.pixmap("psp", 56, theme.tokens().accent))
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(ic)
        t = title_label("Welcome to RPG Pocket")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t)
        s = subtitle_label("Play RPG Maker 2000 and 2003 games on your PSP. Here's how it works:")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(s)
        steps = [
            ("plus", "Add a game", "Drop a game folder or archive into the window. RPG Pocket converts it for the PSP."),
            ("card", "Connect your PSP", "Plug the PSP in with its USB cable, or use a card reader. It shows up on the Memory Stick page."),
            ("sync", "Sync", "Press Sync and the games are copied over. Your saves are always kept safe."),
        ]
        for name, head, text in steps:
            row = QHBoxLayout()
            row.setSpacing(14)
            i = QLabel()
            i.setPixmap(icons.pixmap(name, 24, theme.tokens().accent))
            i.setFixedSize(44, 44)
            i.setAlignment(Qt.AlignmentFlag.AlignCenter)
            i.setStyleSheet(f"background: {theme.tokens().accent_soft}; border-radius: 22px;")
            row.addWidget(i, 0, Qt.AlignmentFlag.AlignTop)
            col = QVBoxLayout()
            col.setSpacing(2)
            h = QLabel(head)
            h.setObjectName("SectionTitle")
            col.addWidget(h)
            col.addWidget(subtitle_label(text))
            row.addLayout(col, 1)
            lay.addLayout(row)
        lay.addSpacing(6)
        btns = QHBoxLayout()
        skip = button("Skip")
        skip.clicked.connect(self.reject)
        btns.addWidget(skip)
        btns.addStretch(1)
        go = primary_button("Get started")
        go.clicked.connect(self.accept)
        go.setDefault(True)
        btns.addWidget(go)
        lay.addLayout(btns)
        # the step texts wrap: size the (fixed-width) dialog from the wrapped height, not the one-line hint
        lay.activate()
        self.setMinimumHeight(lay.totalHeightForWidth(self.width()))
