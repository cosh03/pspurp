"""“Your PSP” panel (Memory Stick page), the model picker and the modding wizard.

Plain-language, one step per page. The wizard only downloads the official installers (pinned, checksum-checked),
copies them to the memory stick and explains the steps done on the PSP. The logic lives in core/modding.py."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QCheckBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy,
                               QStackedWidget, QVBoxLayout, QWidget)

from pspurp.core import modding
from pspurp.core.version import GITHUB_URL
from pspurp.core.errors import PSPURPError
from pspurp.core.modding import PlanKind, Step, Wizard
from pspurp.core.psp_device import (FIRMWARE_HINT, MODELS, USB, Connection, PspInfo, PspModel, write_card_model)
from pspurp.core.report import human_size

from . import theme
from .context import AppContext
from .jobs import Job, guarded
from .widgets import (Card, Chip, ProgressPanel, WrapLabel, button, dialog_layout, confirm, muted_label, primary_button,
                      section_label, show_error, subtitle_label, title_label)
from .widgets import run_modal


def open_url(url: str) -> None:
    QDesktopServices.openUrl(QUrl(url))


def link_button(text: str, url: str) -> QWidget:
    b = button(text, "external")
    b.setToolTip(url)
    b.clicked.connect(lambda: open_url(url))
    return b


# ---- model cards -------------------------------------------------------------------------------------------

class ModelArt(QWidget):
    """A small original drawing of each PSP shape (no photos, no logos)."""

    def __init__(self, key: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key = key
        self.setFixedSize(132, 64)

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = QColor("#2b2f37") if not t.dark else QColor("#3a3f4a")
        if self.key == "street":
            body = QColor("#20232a") if not t.dark else QColor("#4a4f5a")
        screen = QColor("#0f1115")
        key = self.key
        w = {"1000": 124, "2000": 120, "3000": 120, "street": 124, "go": 92}[key]
        h = {"1000": 54, "2000": 50, "3000": 50, "street": 54, "go": 46}[key]
        x, y = (self.width() - w) / 2, (self.height() - h) / 2
        path = QPainterPath()
        path.addRect(QRectF(x, y, w, h))
        p.fillPath(path, body)
        if key == "1000":   # thick edge line
            p.setPen(QPen(QColor(255, 255, 255, 40), 2))
            p.drawLine(int(x + 18), int(y + h - 4), int(x + w - 18), int(y + h - 4))
        sw, sh = w * 0.52, h * 0.70
        if key == "go":
            sw, sh = w * 0.80, h * 0.80
            p.fillRect(QRectF(x + (w - sw) / 2, y + 3, sw, sh), screen)
        else:
            p.fillRect(QRectF(x + (w - sw) / 2, y + (h - sh) / 2, sw, sh), screen)
            # d-pad and buttons
            c = QColor(255, 255, 255, 70)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(c)
            cx, cy = x + w * 0.12, y + h * 0.42
            p.drawRect(QRectF(cx - 6, cy - 2, 12, 4))
            p.drawRect(QRectF(cx - 2, cy - 6, 4, 12))
            bx, by = x + w * 0.88, y + h * 0.42
            for dx, dy in ((0, -6), (0, 6), (-6, 0), (6, 0)):
                p.drawEllipse(QRectF(bx + dx - 2.2, by + dy - 2.2, 4.4, 4.4))
        if key == "3000":   # microphone dot
            p.setBrush(QColor(255, 255, 255, 120))
            p.drawEllipse(QRectF(x + w * 0.36, y + h - 6, 3, 3))
        p.end()


class ModelCard(QWidget):
    clicked = Signal(str)

    def __init__(self, model: PspModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.selected = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(156, 118)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(4)
        lay.addWidget(ModelArt(model.key), 0, Qt.AlignmentFlag.AlignHCenter)
        name = QLabel(model.short)
        name.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        name.setStyleSheet("font-weight: 600;")
        lay.addWidget(name)
        ram = muted_label(f"{model.ram_mb} MB memory")
        ram.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(ram)
        self.setAccessibleName(model.name)

    def set_selected(self, yes: bool) -> None:
        self.selected = yes
        self.update()

    def mousePressEvent(self, _e) -> None:  # noqa: N802
        self.clicked.emit(self.model.key)

    def paintEvent(self, e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setBrush(QColor(t.accent_soft if self.selected else t.surface))
        p.setPen(QPen(QColor(t.accent if self.selected else t.border), 2 if self.selected else 1))
        p.drawRect(r)
        p.end()


class ModelPicker(QWidget):
    """Five plain cards, plus where to find the model number for the one picked."""
    changed = Signal(object)   # PspModel

    def __init__(self, current: Optional[PspModel] = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        grid = QGridLayout()
        grid.setSpacing(10)
        self.cards: dict[str, ModelCard] = {}
        for i, m in enumerate(MODELS):
            c = ModelCard(m)
            c.clicked.connect(self._pick)
            self.cards[m.key] = c
            grid.addWidget(c, i // 3, i % 3)
        lay.addLayout(grid)
        self.hint = WrapLabel("")
        self.hint.setObjectName("Muted")
        lay.addWidget(self.hint)
        self.model: Optional[PspModel] = None
        if current is not None:
            self._pick(current.key, emit=False)
        else:
            self.hint.setText("Not sure? Take the battery out: the label inside shows the model number "
                              "(PSP-1004, PSP-2004, PSP-3004…). The PSP Street and the PSP Go are told apart by their look.")

    def _pick(self, key: str, emit: bool = True) -> None:
        for k, c in self.cards.items():
            c.set_selected(k == key)
        self.model = next(m for m in MODELS if m.key == key)
        self.hint.setText(f"<b>{self.model.name}</b> — {self.model.find_label}<br>{self.model.tell_apart}")
        if emit:
            self.changed.emit(self.model)


class ModelDialog(QDialog):
    """“Unknown — choose your model”: model + firmware, remembered on this memory stick."""

    def __init__(self, card_root: Optional[Path], current: Optional[PspModel], firmware: str,
                 parent: QWidget | None = None, save: Optional[Callable[[Optional[PspModel], str], None]] = None) -> None:
        """``save(model, firmware)`` instead of writing to ``card_root`` (the PSP page writes through the
        connection: the link has no folder on this PC)."""
        super().__init__(parent)
        self.card_root = Path(card_root) if card_root is not None else None
        self.save = save
        self.setWindowTitle("Your PSP")
        lay = dialog_layout(self)
        lay.addWidget(title_label("Which PSP is this?"))
        lay.addWidget(subtitle_label("Saved on this memory stick, so it's remembered for this PSP."))
        self.picker = ModelPicker(current)
        lay.addWidget(self.picker)
        row = QHBoxLayout()
        row.addWidget(QLabel("Firmware:"))
        self.fw = QLineEdit(firmware)
        self.fw.setPlaceholderText("e.g. 6.61")
        self.fw.setMaximumWidth(120)
        row.addWidget(self.fw)
        row.addWidget(muted_label(FIRMWARE_HINT), 1)
        lay.addLayout(row)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        ok = primary_button("Save")
        ok.clicked.connect(self._save)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

    def _save(self) -> None:
        if self.save is not None:
            self.save(self.picker.model, self.fw.text())
            self.accept()
            return
        try:
            write_card_model(self.card_root, self.picker.model, self.fw.text())
        except PSPURPError as e:
            show_error(self, str(e))
            return
        self.accept()


# ---- “Your PSP” panel ----------------------------------------------------------------------------------------

class YourPspPanel(Card):
    """Model, firmware, CFW and permanence from the PSP's own report (device.json), else the model picked by
    hand; how the stick is connected; the way into the wizard."""
    changed = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent, margin=theme.sp(4), spacing=theme.sp(2))
        self.ctx = ctx
        self.info: Optional[PspInfo] = None
        self.conn = Connection()
        self.card_root: Optional[Path] = None
        head = QHBoxLayout()
        head.addWidget(section_label("Your PSP"))
        self.conn_chip = Chip("", "neutral")
        head.addWidget(self.conn_chip)
        head.addStretch(1)
        self.pick_btn = button("Choose model…", "psp")
        self.pick_btn.clicked.connect(self._choose_model)
        head.addWidget(self.pick_btn)
        self.mod_btn = primary_button("Mod this PSP…", "psp")
        self.mod_btn.clicked.connect(self._open_wizard)
        head.addWidget(self.mod_btn)
        # the wizard stays reachable once CFW is permanent: re-check it, or read how other models are done
        self.guide_btn = QPushButton("Modding guide…")
        self.guide_btn.setFlat(True)
        self.guide_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.guide_btn.setToolTip("Open the modding wizard: what your PSP runs and what each step does")
        self.guide_btn.setStyleSheet("QPushButton { border: none; padding: 0; color: palette(link); "
                                     "text-decoration: underline; background: transparent; }")
        self.guide_btn.clicked.connect(self._open_wizard)
        head.addWidget(self.guide_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.body.addLayout(head)
        self.line1 = WrapLabel("")
        self.line1.setStyleSheet("font-weight: 600;")
        self.body.addWidget(self.line1)
        self.line2 = WrapLabel("")
        self.body.addWidget(self.line2)
        self.line3 = muted_label("")
        self.line3.setWordWrap(True)
        self.body.addWidget(self.line3)
        self.setVisible(False)   # until show_info() has a PSP to describe (no empty card with a blank chip)

    def show_info(self, card_root: Optional[Path], info: Optional[PspInfo], conn: Connection) -> None:
        self.card_root = Path(card_root) if card_root else None
        self.info, self.conn = info, conn
        self.conn_chip.set(conn.title, "info" if conn.kind == USB else "neutral")
        self.conn_chip.setToolTip(conn.detail)
        rep = info.report if info else None
        model = info.model if info else None
        if info is None:
            self.line1.setText("")
            self.line2.setText("")
            self.line3.setText("")
            self.mod_btn.setVisible(False)
            self.guide_btn.setVisible(False)
            self.setVisible(False)   # no memory stick: nothing to say about the PSP
            return
        self.setVisible(True)
        fw = info.firmware or "unknown"
        if model is None:
            self.line1.setText("Unknown — choose your model")
            self.line2.setText(f"Firmware: {fw}" if info.firmware else FIRMWARE_HINT)
        else:
            src = "" if not info.picked else "  (chosen by you)"
            self.line1.setText(f"{model.name}  ·  {model.ram_mb} MB  ·  firmware {fw}{src}")
        if rep is not None and rep.modded:
            perm = {True: "permanent ✓", False: "not permanent", None: "permanent: unknown"}[rep.permanent]
            self.line2.setText(f"Custom firmware: {rep.cfw_name} — {perm}" + (f" ({rep.how})" if rep.how and rep.permanent is not True else ""))
        elif rep is not None and rep.emulator:
            self.line2.setText("The last report came from an emulator.")
        elif model is not None:
            self.line2.setText("Custom firmware: unknown until PSPURP runs on this PSP once.")
        when = rep.when_text() if rep else ""
        self.line3.setText((f"Reported by PSPURP on the PSP {when}. " if rep else
                            "PSPURP on the PSP reports the model and firmware the first time it runs. ")
                           + ("A PSP-1000 has 32 MB of memory: big games may not fit." if model and model.ram_mb == 32 else ""))
        self.pick_btn.setVisible(rep is None or rep.model is None)
        if rep is not None and rep.modded and rep.permanent is True:
            self.mod_btn.setVisible(False)
        else:
            self.mod_btn.setVisible(True)
            self.mod_btn.setText("Make CFW permanent…" if rep is not None and rep.modded else "Mod this PSP…")
        self.guide_btn.setVisible(not self.mod_btn.isVisibleTo(self))

    def _choose_model(self) -> None:
        if self.card_root is None:
            return
        info = self.info
        dlg = ModelDialog(self.card_root, info.model if info else None, info.firmware if info else "", self)
        if run_modal(dlg):
            self.changed.emit()

    def _open_wizard(self) -> None:
        if self.card_root is None or self.info is None:
            return
        dlg = ModdingDialog(self.ctx, self.card_root, self.info, self.conn, self)
        run_modal(dlg)
        self.changed.emit()


# ---- the wizard -------------------------------------------------------------------------------------------

STEP_TITLES = {
    Step.RISK: "Before you start",
    Step.MODEL: "Which PSP is it?",
    Step.FIRMWARE: "Check the firmware",
    Step.PREPARE: "Copy the installer to the memory stick",
    Step.ON_PSP: "Install it on the PSP",
    Step.PERSIST: "Make it permanent",
    Step.VERIFY: "Check the result",
}


class ModdingDialog(QDialog):
    def __init__(self, ctx: AppContext, card_root: Path, info: PspInfo, conn: Connection,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.card_root = Path(card_root)
        self.conn = conn
        self.job: Optional[Job] = None
        self.wiz = Wizard(info.report, info.model, info.firmware, conn)
        self.setWindowTitle("Mod your PSP")
        self.setMinimumSize(680, 560)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 18)
        outer.setSpacing(10)
        self.crumb = muted_label("")
        outer.addWidget(self.crumb)
        self.title = title_label("")
        outer.addWidget(self.title)
        self.page_host = QWidget()
        self.page_lay = QVBoxLayout(self.page_host)
        self.page_lay.setContentsMargins(0, 0, 0, 0)
        self.page_lay.setSpacing(10)
        outer.addWidget(self.page_host, 1)
        self.blocker = muted_label("")
        self.blocker.setWordWrap(True)
        outer.addWidget(self.blocker)
        row = QHBoxLayout()
        self.cancel_btn = button("Close")
        self.cancel_btn.clicked.connect(self.reject)
        row.addWidget(self.cancel_btn)
        row.addStretch(1)
        self.back_btn = button("Back")
        self.back_btn.clicked.connect(self._back)
        row.addWidget(self.back_btn)
        self.next_btn = primary_button("Next")
        self.next_btn.clicked.connect(self._next)
        row.addWidget(self.next_btn)
        outer.addLayout(row)
        self.verify_timer = QTimer(self)
        self.verify_timer.setInterval(3000)
        self.verify_timer.timeout.connect(self._verify)
        self._render()

    # --- navigation
    def _next(self) -> None:
        if self.wiz.at_end:
            self.accept()
            return
        self.wiz.next()
        self._render()

    def _back(self) -> None:
        self.wiz.back()
        self._render()

    def _update_nav(self) -> None:
        why = self.wiz.blocker()
        self.blocker.setText(why)
        self.blocker.setVisible(bool(why))
        self.back_btn.setEnabled(self.wiz.index > 0 and self.job is None)
        self.next_btn.setEnabled((self.wiz.can_next() or self.wiz.at_end and not why) and self.job is None)
        self.next_btn.setText("Done" if self.wiz.at_end and not why else "Next")

    def _clear(self) -> None:
        def drop(lay) -> None:
            while lay.count():
                it = lay.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
                elif it.layout() is not None:
                    drop(it.layout())
        drop(self.page_lay)

    def _render(self) -> None:
        self._clear()
        steps = self.wiz.steps()
        st = self.wiz.step
        plan = self.wiz.plan
        known = not (plan.kind == PlanKind.UNSUPPORTED and self.wiz.firmware is None)
        self.crumb.setText(f"Step {self.wiz.index + 1} of {len(steps)}" + (f"  ·  {plan.summary}" if known else ""))
        self.title.setText(STEP_TITLES[st])
        getattr(self, "_page_" + st.value)()
        self.page_lay.addStretch(1)
        if st == Step.VERIFY:
            self._verify()
            self.verify_timer.start()
        else:
            self.verify_timer.stop()
        self._update_nav()

    def _add_left(self, w: QWidget) -> None:
        self.page_lay.addWidget(w, 0, Qt.AlignmentFlag.AlignLeft)

    def _text(self, html: str, muted: bool = False) -> WrapLabel:
        w = WrapLabel(html)
        w.setTextFormat(Qt.TextFormat.RichText)
        if muted:
            w.setObjectName("Muted")
        self.page_lay.addWidget(w)
        return w

    def _steps(self, items: list[str]) -> None:
        html = "<ol style='margin-left:-20px'>" + "".join(f"<li style='margin-bottom:6px'>{i}</li>" for i in items) + "</ol>"
        self._text(html)

    # --- pages
    def _page_risk(self) -> None:
        t = theme.tokens()
        box = Card(margin=14, spacing=6)
        box.setObjectName("RiskBox")
        box.setStyleSheet(f"QFrame#RiskBox {{ background: {t.danger_soft}; border: 1px solid {t.danger}; border-radius: 0; }}")
        lab = WrapLabel(
            "<b>Custom firmware is unofficial software. You install it at your own risk.</b><br><br>"
            "• It changes the PSP's system software. If the power is cut while an installer writes, the PSP may "
            "no longer start (“brick”).<br>"
            "• PSPURP only downloads the official files from the projects' own pages, checks them, and copies them "
            "to the memory stick. It never runs them on your computer.<br>"
            "• Nothing changes on the PSP until <b>you</b> start the installer there and confirm on the PSP.<br>"
            f"• Charge the battery to at least {modding.MIN_BATTERY} % and keep the charger plugged in. "
            "Don't take the memory stick out or turn the PSP off while an installer works.")
        lab.setTextFormat(Qt.TextFormat.RichText)
        box.body.addWidget(lab)
        self.page_lay.addWidget(box)
        self._text("<b>Words you'll see:</b> <b>custom firmware (CFW)</b>: a patch that lets the PSP run homebrew "
                   "like PSPURP (here: ARK-5, or PRO / ME). <b>Firmware version</b>: the PSP's system software, shown "
                   "in Settings › System Settings › System Information. <b>Live / temporary</b>: the CFW stays on "
                   "until the PSP is fully turned off. <b>Permanent</b>: it starts by itself every time "
                   "(CustomIPL for ARK, Infinity for PRO / ME). <b>Game › Memory Stick</b>: the PSP's own menu where "
                   "the installers appear.", muted=True)
        if self.wiz.persistence_only:
            self._text("Your PSP already runs custom firmware, so only the step that makes it permanent is left.")
        cb = QCheckBox("I understand the risks and want to continue")
        cb.setChecked(self.wiz.risk_accepted)
        cb.toggled.connect(lambda v: (self.wiz.accept_risk(v), self._update_nav()))
        self.page_lay.addWidget(cb)
        self._add_left(link_button("Read the full notes and sources", f"{GITHUB_URL}/blob/main/docs/MODDING.md"))

    def _page_model(self) -> None:
        if self.wiz.report is not None and self.wiz.report.model is not None:
            self._text(f"PSPURP on the PSP reported: <b>{self.wiz.report.model.name}</b>.")
        picker = ModelPicker(self.wiz.model)
        picker.changed.connect(lambda m: (self.wiz.set_model(m), self._save_model(), self._update_nav()))
        self.page_lay.addWidget(picker)

    def _save_model(self) -> None:
        try:
            write_card_model(self.card_root, self.wiz.model, self.wiz.firmware_text)
        except PSPURPError:
            pass   # remembering it is a convenience

    def _page_firmware(self) -> None:
        self._text(FIRMWARE_HINT)
        row = QHBoxLayout()
        row.addWidget(QLabel("System Software version:"))
        fw = QLineEdit(self.wiz.firmware_text)
        fw.setPlaceholderText("e.g. 6.61")
        fw.setMaximumWidth(120)
        row.addWidget(fw)
        row.addStretch(1)
        host = QWidget()
        host.setLayout(row)
        self.page_lay.addWidget(host)
        self.fw_note = self._text("")
        self.fw_links = QHBoxLayout()
        lh = QWidget()
        lh.setLayout(self.fw_links)
        self.page_lay.addWidget(lh)

        def changed(text: str) -> None:
            self.wiz.set_firmware(text)
            self._save_model()
            plan = self.wiz.plan
            while self.fw_links.count():
                it = self.fw_links.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
            if self.wiz.firmware is None:
                self.fw_note.setText("")
            elif plan.kind == PlanKind.UPDATE_FIRMWARE:
                self.fw_note.setText(
                    plan.summary + "<br><br>How: download Sony's update file (EBOOT.PBP, 32.6 MB, from Sony's own "
                    "server), put it on the memory stick as <b>PSP/GAME/UPDATE/EBOOT.PBP</b> (make the UPDATE folder "
                    "if it isn't there), then on the PSP open <b>Game › Memory Stick › PSP Update ver 6.61</b>. "
                    "Charger in, and don't turn the PSP off while it updates. Then come back here.")
                self.fw_links.addWidget(link_button("Download Sony's 6.61 update", modding.SONY_661_EBOOT))
                self.fw_links.addWidget(link_button("Sony's update page (archived)", modding.SONY_UPDATE_PAGE))
            elif plan.kind == PlanKind.ARK4_LIVE:
                self.fw_note.setText(plan.summary)
                self.fw_links.addWidget(link_button("ARK's instructions", modding.FASTERARK.page))
            elif plan.kind == PlanKind.UNSUPPORTED:
                self.fw_note.setText(plan.summary)
            else:
                self.fw_note.setText(f"{self.wiz.firmware_text.strip()} is fine. " + plan.summary)
            self.fw_links.addStretch(1)
            self._update_nav()
        fw.textChanged.connect(changed)
        changed(fw.text())

    def _page_prepare(self) -> None:
        plan = self.wiz.plan
        for d in plan.downloads:
            c = Card(margin=12, spacing=4)
            c.body.addWidget(section_label(f"{d.tool} {d.version}"))
            c.body.addWidget(muted_label(f"{Path(d.url).name}  ·  {human_size(d.size)}  ·  SHA-256 {d.sha256[:16]}…"))
            row = QHBoxLayout()
            row.addWidget(link_button("Release page", d.release_page))
            row.addWidget(link_button("Its instructions", d.page))
            row.addStretch(1)
            c.body.addLayout(row)
            self.page_lay.addWidget(c)
        where = ("PSP/GAME/UPDATE (the Infinity installer)" if plan.kind == PlanKind.PERSIST_INFINITY else
                 "PSP/GAME/CustomIPL" if plan.kind == PlanKind.PERSIST_CIPL else
                 "PSP/GAME/FasterARK, PSP/GAME/CustomIPL and PSP/SAVEDATA/ARK_01234")
        self._text(f"PSPURP downloads it from the official release, checks the checksum and copies it to {where} on "
                   f"this memory stick ({self.card_root}). It is not run on this computer.")
        for n in plan.notes:
            self._text("ⓘ " + n, muted=True)
        self.progress = ProgressPanel(cancellable=True)
        self.progress.setVisible(False)
        self.progress.cancel_requested.connect(lambda: self.job.cancel() if self.job else None)
        self.page_lay.addWidget(self.progress)
        self.result = self._text("")
        if self.wiz.prepared:
            self.result.setText("✓ Copied to the memory stick.")
        self.go_btn = primary_button("Download and copy" if not self.wiz.prepared else "Copy again", "download")
        self.go_btn.clicked.connect(lambda: self._prepare(False))
        self.page_lay.addWidget(self.go_btn, 0, Qt.AlignmentFlag.AlignLeft)

    def _prepare(self, replace: bool) -> None:
        plan, model, root = self.wiz.plan, self.wiz.model, self.card_root

        def work(progress=None, cancel=None):
            from pspurp.core.jobs import Reporter
            rep = Reporter(progress)
            archive = modding.download(plan.downloads[0], rep.sub(0, 0.6), cancel)
            return modding.stage(plan, root, archive, model, replace, rep.sub(0.6, 1.0), cancel)

        self.go_btn.setEnabled(False)
        self.progress.reset()
        self.progress.setVisible(True)
        self.job = Job(work)
        self.job.progress.connect(self.progress.update_progress)
        ctx = self.ctx   # files written for a closed dialog still change the card's contents
        self.job.finished_ok.connect(guarded(self, self._prepared, gone=lambda _r: ctx.card_contents_changed.emit()))
        self.job.failed.connect(self._prepare_failed)
        self.job.cancelled.connect(guarded(self, lambda: self._prepare_failed("Cancelled.", "")))
        self.job.start()
        self._update_nav()

    def _prepared(self, res) -> None:
        self.job = None
        self.progress.setVisible(False)
        self.wiz.mark_prepared()
        n = len(res.copied)
        extra = f" Old files kept as .bak: {len(res.backups)}." if res.backups else ""
        launcher = (" PSPURP's launcher will offer it in Start › System." if res.staged_item and modding.pspurp_dir(self.card_root)
                    else "")
        self.result.setText(f"✓ Copied to the memory stick ({n} file{'s' if n != 1 else ''} written).{extra}{launcher}")
        self.go_btn.setText("Copy again")
        self.go_btn.setEnabled(True)
        self.ctx.card_contents_changed.emit()
        self._update_nav()

    def _prepare_failed(self, msg: str, details: str) -> None:
        err = self.job.error if self.job is not None else None
        self.job = None
        self.progress.setVisible(False)
        self.go_btn.setEnabled(True)
        self._update_nav()
        if isinstance(err, modding.StageConflict):
            if confirm(self, "Replace files on the memory stick?", str(err), "Replace"):
                self._prepare(True)
            return
        if msg != "Cancelled.":
            show_error(self, msg, details, title="Couldn't prepare the installer")

    def _usb_or_reader(self) -> str:
        return self.conn.guide_now

    def _page_on_psp(self) -> None:
        self._text("<b>Not yet confirmed on a real PSP.</b> These ARK-5 steps follow ARK's own documentation; PSPURP "
                   "has only been tested on a PSP that already had PRO. If a screen on the PSP looks different from "
                   "what's described here, follow what the PSP shows and ARK's instructions.", muted=True)
        self._steps([
            self._usb_or_reader(),
            "Plug in the charger. Open <b>Game › Memory Stick › FasterARK</b> and start it. Let it work and follow "
            "its screens.",
            "When it's done, ARK runs until the PSP is turned off or restarted (“Live”). After a full restart you start "
            "FasterARK again — unless you make it permanent in the next step.",
            "Start <b>PSPURP</b> on the PSP once: it writes a report that this wizard reads to check the result.",
        ])
        self._add_left(link_button("FasterARK's own instructions", modding.FASTERARK.page))
        cb = QCheckBox("Also make it permanent afterwards (CustomIPL)")
        cb.setChecked(self.wiz.want_persist)
        cb.toggled.connect(lambda v: (self.wiz.set_want_persist(v), self._render()))
        self.page_lay.addWidget(cb)

    def _page_persist(self) -> None:
        plan = self.wiz.plan
        t = theme.tokens()
        warn = WrapLabel(f"<b>This step writes to the PSP's system area.</b> Charger connected, battery at least "
                         f"{modding.MIN_BATTERY} %, memory stick in, and don't turn the PSP off until it says it's done.")
        warn.setTextFormat(Qt.TextFormat.RichText)
        warn.setStyleSheet(f"color: {t.danger};")
        self.page_lay.addWidget(warn)
        if plan.kind == PlanKind.PERSIST_INFINITY:
            # the flow confirmed on a PSP Street (PRO, 6.60) and in Infinity's README
            self._steps([
                self._usb_or_reader(),
                "Run your custom firmware's own installer first: <b>PRO Update</b> (PROUPDATE) from "
                "<b>Game › Memory Stick</b>.",
                "Open <b>Game › Memory Stick › Infinity</b>. It runs on its own, no Fast Recovery needed. The first run "
                "installs it: choose <b>Install/Update Infinity</b>. (With your custom firmware running, "
                "<b>PSPURP › Start › System › Make CFW permanent</b> can start it too.)",
                "Start Infinity <b>again</b>. Its <b>Configuration</b> page lists \u201cInstalled modules: PRO CFW by "
                "Coldbird / ME CFW by neur0n\u201d. Pick <b>PRO</b> with the D-pad and ✕.",
                "Turn the PSP fully off and on: the custom firmware now starts by itself. Start PSPURP once so it "
                "writes a new report.",
            ])
            self._text("Holding HOME while turning the PSP on starts it without the custom firmware. Holding R + Square "
                       "at power-on writes diagnostics to infinity_error.bin on the memory stick. To remove Infinity "
                       "later, its author points to Chronoswitch.", muted=True)
            self._add_left(link_button("Infinity's own instructions", modding.INFINITY.page))
        else:
            self._steps([
                self._usb_or_reader() if self.wiz.persistence_only else "Keep ARK running (from the step before).",
                "Open <b>PSPURP › Start › System › Make CFW permanent</b>, or <b>Game › Memory Stick › Custom IPL</b>, and "
                "follow its screens.",
                "Turn the PSP off and on again: ARK should now start by itself. Start PSPURP once so it writes a new report.",
            ])
            self._text("ARK's recovery: with the full FasterARK package (DC10) installed, holding L while turning the PSP "
                       "on starts DC-ARK.", muted=True)
            row = QHBoxLayout()
            row.addWidget(link_button("ARK's cIPL notes", modding.ARK_CIPL_PAGE))
            row.addWidget(link_button("Recovery", modding.ARK_RECOVERY_PAGE))
            row.addStretch(1)
            h = QWidget()
            h.setLayout(row)
            self.page_lay.addWidget(h)

    def _page_verify(self) -> None:
        self.verify_label = WrapLabel("")
        self.verify_label.setStyleSheet("font-size: 15px; font-weight: 600;")
        self.page_lay.addWidget(self.verify_label)
        how = ("Start PSPURP on the PSP, then connect it again with USB mode (Settings › USB Connection)."
               if self.conn.kind == USB else
               "Start PSPURP on the PSP, then put the memory stick back in the card reader.")
        self.verify_hint = self._text(how, muted=True)
        b = button("Check again", "sync")
        b.clicked.connect(self._verify)
        self.page_lay.addWidget(b, 0, Qt.AlignmentFlag.AlignLeft)

    def _verify(self) -> None:
        if self.wiz.step != Step.VERIFY:
            return
        from pspurp.core.psp_device import read_device_report
        rep = read_device_report(self.card_root) if self.card_root.is_dir() else None
        v = self.wiz.verify(rep)
        if not hasattr(self, "verify_label"):
            return
        try:
            if v is None:
                self.verify_label.setText("No report from the PSP yet.")
            else:
                self.verify_label.setText(v.text + (f"   (reported {v.report_time})" if v.report_time else ""))
        except RuntimeError:   # page already gone
            pass
