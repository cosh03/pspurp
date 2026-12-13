"""The running sync and its result, as the PSP page shows them (and the device page may reuse).

    panel = SyncProgressPanel()                  # bar + "what now" line + numbers line + Stop
    panel.start()                                # at once on the click: "Starting…", moving bar
    panel.set_progress(stats, message)           # core.sync_stats.SyncStats (None before the copy) + the step
    panel.stopping()                             # at once on Stop
    panel.stop_requested.connect(model.cancel)

    box = SyncSummaryBox()                       # psp_model.SyncSummary: headline, numbers, failed files
    box.show_summary(summary); box.dismissed.connect(model.dismiss_summary)

No model knowledge here: both take plain values, so a test or another page can drive them.
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QToolButton, QVBoxLayout, QWidget

from pspurp.core import human_size
from pspurp.core.sync_stats import SyncStats, rate_text, short_duration

from . import icons, theme
from .widgets import WrapLabel, button, chip_colors

FAILED_FILES_SHOWN = 12        # the summary lists this many failed files, then "and N more"
COLLATERAL = "not written"     # core.cardfs: a file of a folder that failed because another file of it did


def stats_line(st: Optional[SyncStats]) -> str:
    """"34 of 81 files · 2.2 of 5.3 MB · 1.4 MB/s · about 5 s left"."""
    if st is None or not st.files_total:
        return ""
    bits = [f"{min(st.files_done + (1 if st.current else 0), st.files_total)} of {st.files_total} files"
            if st.files_total > 1 else "1 file"]
    if st.bytes_total:
        bits.append(f"{human_size(st.bytes_done)} of {human_size(st.bytes_total)}")
    r = rate_text(st.rate)
    if r and st.elapsed >= 0.5:
        bits.append(r)
    left = short_duration(st.eta)
    if left and st.files_done < st.files_total:
        bits.append(f"{left} left")
    return " · ".join(bits)


class SyncProgressPanel(QWidget):
    stop_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SyncProgress")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, theme.sp(1), 0, theme.sp(1))
        lay.setSpacing(theme.sp(1))
        top = QHBoxLayout()
        top.setSpacing(theme.sp(2))
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)              # moving until the first numbers come
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(12)
        top.addWidget(self.bar, 1)
        self.percent = QLabel("")
        self.percent.setObjectName("Muted")
        self.percent.setMinimumWidth(theme.sp(9))
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.percent)
        self.stop_btn = button("Stop")
        self.stop_btn.setToolTip("Stop after the current file. Anything half-copied is finished by the next sync")
        self.stop_btn.clicked.connect(self._stop)
        top.addWidget(self.stop_btn)
        lay.addLayout(top)
        self.now = WrapLabel("Starting…")    # "Copying “Big Game”: track031.wav"
        self.now.setAccessibleName("Sync step")
        lay.addWidget(self.now)
        self.numbers = QLabel("")
        self.numbers.setObjectName("Muted")
        self.numbers.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.numbers)
        self._stopping = False
        self.updates = 0                     # set_progress calls that changed what shows (tests, perf)

    # --- states ---
    def start(self, text: str = "Starting…") -> None:
        self._stopping = False
        self.stop_btn.setEnabled(True)
        self.stop_btn.setText("Stop")
        self.bar.setRange(0, 0)
        self.percent.setText("")
        self.now.setText(text)
        self.numbers.setText("")

    def stopping(self) -> None:
        self._stopping = True
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("Stopping…")
        self.now.setText("Stopping after the current file…")

    def _stop(self) -> None:
        self.stopping()
        self.stop_requested.emit()

    def set_progress(self, stats: Optional[SyncStats], message: str = "", item_title: str = "") -> None:
        if stats is not None and stats.files_total:
            frac = stats.fraction
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(frac * 1000))
            self.percent.setText(f"{int(frac * 100)}%")
            numbers = stats_line(stats)
            if self._stopping:
                now = "Stopping after the current file…"
            elif stats.current:
                what = f"“{item_title}”" if item_title else "files"
                now = f"Copying {what}: {stats.current_name}"
            else:
                now = message or "Finishing…"
        else:
            self.bar.setRange(0, 0)
            self.percent.setText("")
            numbers = ""
            now = "Stopping…" if self._stopping else (message or "Starting…")
        if (now, numbers) != (self.now.text(), self.numbers.text()):
            self.updates += 1
        self.now.setText(now)
        self.numbers.setText(numbers)
        self.numbers.setVisible(bool(numbers))


class SyncSummaryBox(QWidget):
    """The last sync's result: a coloured edge, headline + numbers, what didn't sync and why, a close button."""
    dismissed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SyncSummary")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.sp(2))
        self.edge = QWidget()
        self.edge.setFixedWidth(3)
        row.addWidget(self.edge)
        self.icon = QLabel()
        self.icon.setFixedSize(22, 22)
        row.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(theme.sp(1))
        self.headline = WrapLabel(name="DetailTitle")
        self.detail = WrapLabel(name="Muted")
        self.body = WrapLabel()
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        col.addWidget(self.headline)
        col.addWidget(self.detail)
        col.addWidget(self.body)
        row.addLayout(col, 1)
        self.close_btn = QToolButton()
        self.close_btn.setText("×")
        self.close_btn.setToolTip("Hide this")
        self.close_btn.setAccessibleName("Hide the sync result")
        self.close_btn.setAutoRaise(True)
        self.close_btn.clicked.connect(self.dismissed.emit)
        row.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.kind = ""

    def show_summary(self, s) -> None:
        self.kind = s.kind
        self.retheme()
        self.headline.setText(s.headline)
        self.detail.setText(s.detail)
        self.detail.setVisible(bool(s.detail))
        self.body.setText(summary_body(s))
        self.body.setVisible(bool(self.body.text()))

    def retheme(self) -> None:
        """The edge and icon in the result's colour (again after theme.retheme_all: the Theme setting changed)."""
        if not self.kind:
            return
        fg, _bg = chip_colors(self.kind)
        self.edge.setStyleSheet(f"background: {fg};")
        self.icon.setPixmap(icons.pixmap({"ok": "check", "warn": "warning", "danger": "cross"}.get(self.kind, "info"),
                                         18, fg))


def summary_body(s) -> str:
    """The lines under the headline: what didn't sync (and why), the files the PSP didn't take, what waits."""
    lines = []
    for title, why in s.failed:
        lines.append(f"✗ {title}: {why}" if title else f"✗ {why}")
    if s.failed_files:
        n = len(s.failed_files)
        lines.append(f"{n} file{'s' if n != 1 else ''} not written:")
        # a game folder goes on whole or not at all: one refused file leaves its siblings "not written" without
        # a reason of their own. Name the files with a reason; count the others.
        real = [(rel, why) for rel, why in s.failed_files if why != COLLATERAL]
        shown = (real or list(s.failed_files))[:FAILED_FILES_SHOWN]
        for rel, why in shown:
            lines.append(f"   {rel}: {why}")
        more = n - len(shown)
        if more and real:
            lines.append(f"   … and {more} more file{'s' if more != 1 else ''} not written with "
                         f"{'it' if len(real) == 1 else 'them'} (a game goes onto the PSP whole or not at all)")
        elif more:
            lines.append(f"   … and {more} more")
    if s.waiting:
        names = ", ".join(s.waiting[:4]) + (f" and {len(s.waiting) - 4} more" if len(s.waiting) > 4 else "")
        lines.append(f"Waiting for the next sync: {names}")
    if s.done and (s.failed or s.failed_files or s.waiting or len(s.done) <= 6):
        names = ", ".join(s.done[:6]) + (f" and {len(s.done) - 6} more" if len(s.done) > 6 else "")
        lines.append(f"✓ {names}")
    return "\n".join(lines)
